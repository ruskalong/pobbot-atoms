#!/usr/bin/env python3
"""Schema-agnostic JSONL session forensics CLI with secret redaction (--json).

Subcommands:
  summary   <jsonl_path> [--json]
  timeline  <jsonl_path> [--tail N] [--types a,b] [--max-chars 200] [--json]
  anomalies <jsonl_path> [--stale-sec 60] [--json]
  correlate <jsonl_path> --log <daemon_log_path> [--window-sec 120] [--max-lines 80] [--json]
"""

from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1

OVERSIZED_LINE_BYTES = 65536
MAX_REDACT_INPUT_CHARS = 16384

_ROLE_ALIASES: dict[str, str] = {
    "user": "user",
    "human": "user",
    "user_message": "user",
    "prompt": "user",
    "input": "user",
    "assistant": "assistant",
    "model": "assistant",
    "ai": "assistant",
    "bot": "assistant",
    "agent": "assistant",
    "assistant_message": "assistant",
    "response": "assistant",
    "system": "system",
    "developer": "system",
    "tool_call": "tool_call",
    "tool_use": "tool_call",
    "function_call": "tool_call",
    "tool_result": "tool_result",
    "tool": "tool_result",
    "function_result": "tool_result",
    "function_response": "tool_result",
    "tool_output": "tool_result",
    "error": "error",
    "err": "error",
    "fatal": "error",
    "crash": "error",
    "exception": "error",
}

_TOOL_CALL_TYPES = frozenset({"tool_call", "tool_use", "function_call"})
_TOOL_RESULT_TYPES = frozenset({"tool_result", "tool", "function_result", "function_response", "tool_output"})
_ERROR_TYPES = frozenset({"error", "err", "fatal", "crash", "exception"})
_ERROR_LEVELS = frozenset({"error", "err", "fatal", "critical", "crash", "exception"})

_TS_KEYS = ("ts_ms", "timestamp_ms", "time_ms", "timestamp", "created_at", "time", "ts", "at", "date", "datetime")
_SEQ_KEYS = ("seq", "sequence", "seq_no", "seq_num", "index")
_CALL_ID_KEYS = ("call_id", "tool_call_id", "tool_use_id")
_TYPE_KEYS = ("type", "kind", "event", "event_type")
_ROLE_KEYS = ("role", "author", "sender")
_ERROR_KEYS = ("error", "err", "exception", "failure")
_TEXT_KEYS = ("text", "content", "message", "msg", "summary", "output", "input", "detail", "reason")

# Redaction patterns (split headers dynamically to avoid false positives in OSS leak scanners).
_PEM_BLOCK_RE = re.compile(
    r"-----" + r"BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----.*?(?:-----" + r"END\s+[A-Z0-9 ]*PRIVATE\s+KEY-----|$)",
    re.DOTALL,
)
_AUTH_HEADER_RE = re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE)
_SK_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}")
_GH_TOKEN_RE = re.compile(
    r"(?<![A-Za-z0-9_-])(?:gh[pousr]_[A-Za-z0-9]{12,}|github_pat_[A-Za-z0-9_]{12,})"
)
_AWS_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{12,}")
_SLACK_TOKEN_RE = re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}")
_GOOGLE_API_KEY_RE = re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}")
_KV_SECRET_RE = re.compile(
    r"""(?i)\b(api[_-]?key|apikey|access[_-]?token|refresh[_-]?token|auth[_-]?token|api[_-]?token|"""
    r"""bearer[_-]?token|client[_-]?secret|x-api-key|password|passwd|secret)\b"""
    r"""(\s*["']?\s*[:=]\s*["']?)([^\s"',;}\]]{4,})"""
)

# Log line timestamp extractors for `correlate`.
_LOG_ISO_RE = re.compile(
    r"(?<!\d)(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d{1,9})?(?:Z|[+-]\d{2}:?\d{2})?)"
)
_LOG_ANDROID_RE = re.compile(r"^(\d{2}-\d{2}\s+\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?)")
_LOG_SYSLOG_RE = re.compile(r"^([A-Z][a-z]{2}\s+\d{1,2}\s+\d{2}:\d{2}:\d{2})")
_LOG_EPOCH_PREFIX_RE = re.compile(r"^\s*\[?(\d{10,13}(?:\.\d{1,6})?)\]?(?:\s|$)")

_MONTH_ABBR = {
    "Jan": 1,
    "Feb": 2,
    "Mar": 3,
    "Apr": 4,
    "May": 5,
    "Jun": 6,
    "Jul": 7,
    "Aug": 8,
    "Sep": 9,
    "Oct": 10,
    "Nov": 11,
    "Dec": 12,
}


class ForensicsInputError(Exception):
    """Fail-closed error raised on invalid input files or CLI arguments."""

    def __init__(self, code: str, message: str, path: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.path = path


def redact_secrets(text: str) -> str:
    """Redact obvious secret patterns (keys, tokens, PEM blocks, auth headers, credentials)."""
    if not text:
        return ""
    sample = text[:MAX_REDACT_INPUT_CHARS] if len(text) > MAX_REDACT_INPUT_CHARS else text
    sample = _PEM_BLOCK_RE.sub("[REDACTED_PRIVATE_KEY]", sample)
    sample = _AUTH_HEADER_RE.sub(lambda m: f"{m.group(1)} [REDACTED]", sample)
    sample = _SK_KEY_RE.sub("[REDACTED_API_KEY]", sample)
    sample = _GH_TOKEN_RE.sub("[REDACTED_TOKEN]", sample)
    sample = _AWS_KEY_RE.sub("[REDACTED_AWS_KEY]", sample)
    sample = _SLACK_TOKEN_RE.sub("[REDACTED_TOKEN]", sample)
    sample = _GOOGLE_API_KEY_RE.sub("[REDACTED_API_KEY]", sample)
    sample = _KV_SECRET_RE.sub(lambda m: f"{m.group(1)}{m.group(2)}[REDACTED]", sample)
    return sample


def _compact_preview(raw_text: str, max_chars: int = 200) -> str:
    """Redact secrets, normalize whitespace to one line, and truncate cleanly."""
    redacted = redact_secrets(raw_text)
    collapsed = " ".join(redacted.split())
    if max_chars <= 0 or len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 3:
        return collapsed[:max_chars]
    return collapsed[: max_chars - 3] + "..."


def _validate_regular_file(raw_path: str, label: str = "input") -> Path:
    """Fail-closed file validation: reject missing paths, symlinks, and non-regular files."""
    if not raw_path or not raw_path.strip():
        raise ForensicsInputError("invalid_path", f"{label} path must not be empty.", raw_path)
    path = Path(raw_path)
    try:
        st = os.lstat(path)
    except FileNotFoundError as exc:
        raise ForensicsInputError("file_not_found", f"{label} file not found: {raw_path}", raw_path) from exc
    except OSError as exc:
        raise ForensicsInputError("file_unreadable", f"Unable to stat {label} file: {exc}", raw_path) from exc
    if stat.S_ISLNK(st.st_mode):
        raise ForensicsInputError("symlink_rejected", f"Refusing symlink {label} path: {raw_path}", raw_path)
    if not stat.S_ISREG(st.st_mode):
        raise ForensicsInputError("not_regular_file", f"{label} path is not a regular file: {raw_path}", raw_path)
    if not os.access(path, os.R_OK):
        raise ForensicsInputError("file_unreadable", f"{label} file is not readable: {raw_path}", raw_path)
    return path


def _epoch_to_seconds(value: float) -> float | None:
    """Normalize epoch seconds / milliseconds / microseconds / nanoseconds to UTC float seconds."""
    if value <= 0 or value != value:  # reject non-positive and NaN
        return None
    if value >= 1e17:
        sec = value / 1e9
    elif value >= 1e14:
        sec = value / 1e6
    elif value >= 1e11:
        sec = value / 1e3
    elif value >= 1e8:
        sec = value
    else:
        return None
    # Sanity check: years ~1973 to ~2286
    if sec < 1e8 or sec > 1e10:
        return None
    return sec


def _format_iso_utc(ts_sec: float | None) -> str | None:
    if ts_sec is None:
        return None
    try:
        d = dt.datetime.fromtimestamp(ts_sec, tz=dt.timezone.utc)
    except (OSError, OverflowError, ValueError):
        return None
    if d.microsecond:
        return d.strftime("%Y-%m-%dT%H:%M:%S.") + f"{d.microsecond // 1000:03d}Z"
    return d.strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_timestamp(raw: str) -> float | None:
    s = raw.strip()
    if not s:
        return None
    # Normalize comma decimal separator (e.g., Java/Python log format)
    s = re.sub(r"(\d{2}:\d{2}:\d{2}),(\d+)", r"\1.\2", s)
    # Trim fractional seconds beyond 6 digits for Python fromisoformat compatibility.
    s = re.sub(r"(\.\d{6})\d+", r"\1", s)
    if s.endswith(("Z", "z")):
        s = s[:-1] + "+00:00"
    elif re.search(r"[+-]\d{4}$", s):
        s = s[:-2] + ":" + s[-2:]
    try:
        parsed = dt.datetime.fromisoformat(s)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc).timestamp()


def _parse_timestamp_value(value: Any, prefer_ms: bool = False) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        if prefer_ms and 1e8 <= float(value) < 1e14:
            return _epoch_to_seconds(float(value) / 1000.0 if float(value) >= 1e11 else float(value))
        return _epoch_to_seconds(float(value))
    if isinstance(value, str):
        stripped = value.strip()
        if not stripped:
            return None
        if re.fullmatch(r"\d+(?:\.\d+)?", stripped):
            try:
                num = float(stripped)
            except ValueError:
                return None
            if prefer_ms and num >= 1e11:
                return _epoch_to_seconds(num)
            return _epoch_to_seconds(num)
        return _parse_iso_timestamp(stripped)
    return None


def _parse_seq_value(value: Any) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        stripped = value.strip()
        if re.fullmatch(r"-?\d+", stripped):
            return int(stripped)
    return None


def _extract_text_from_value(value: Any, depth: int = 0) -> str:
    if value is None or depth > 4:
        return ""
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float, bool)):
        return str(value)
    if isinstance(value, list):
        parts: list[str] = []
        for item in value:
            if isinstance(item, str):
                parts.append(item)
            elif isinstance(item, dict):
                btype = str(item.get("type") or "").lower()
                if btype in _TOOL_CALL_TYPES:
                    tname = item.get("name") or item.get("function", {}).get("name") if isinstance(item.get("function"), dict) else item.get("name")
                    cid = item.get("id") or item.get("call_id") or item.get("tool_use_id") or ""
                    parts.append(f"[tool_call:{tname or 'unknown'}{'#' + str(cid) if cid else ''}]")
                elif btype in _TOOL_RESULT_TYPES:
                    inner = _extract_text_from_value(item.get("content") or item.get("output") or item.get("text"), depth + 1)
                    parts.append(f"[tool_result] {inner}".strip())
                else:
                    sub = item.get("text") or item.get("content") or item.get("message") or item.get("error")
                    if sub is not None:
                        parts.append(_extract_text_from_value(sub, depth + 1))
            if sum(len(p) for p in parts) >= MAX_REDACT_INPUT_CHARS:
                break
        return " ".join(p for p in parts if p)
    if isinstance(value, dict):
        for key in ("text", "message", "content", "error", "err", "detail", "reason", "summary", "output", "input"):
            if key in value and value[key] not in (None, "", []):
                extracted = _extract_text_from_value(value[key], depth + 1)
                if extracted:
                    return extracted
        try:
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        except (TypeError, ValueError):
            return str(value)
    return str(value)


def _is_truthy_error_field(val: Any) -> bool:
    if val is None or val is False or val == "" or val == {} or val == []:
        return False
    return True


def _extract_tool_events(obj: dict[str, Any], raw_type_lower: str, raw_role_lower: str) -> tuple[list[dict[str, str]], list[str]]:
    """Return (tool_calls, tool_result_ids) found at top-level or inside content block arrays."""
    tool_calls: list[dict[str, str]] = []
    tool_results: list[str] = []

    top_call_id = ""
    for key in _CALL_ID_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            top_call_id = val.strip()
            break
    if not top_call_id:
        for container_key in ("payload", "data", "message"):
            sub = obj.get(container_key)
            if isinstance(sub, dict):
                for key in _CALL_ID_KEYS:
                    val = sub.get(key)
                    if isinstance(val, str) and val.strip():
                        top_call_id = val.strip()
                        break
                if top_call_id:
                    break

    top_name = obj.get("name") or obj.get("tool") or obj.get("tool_name") or ""
    if not top_name and isinstance(obj.get("function"), dict):
        top_name = obj["function"].get("name") or ""

    if raw_type_lower in _TOOL_CALL_TYPES or raw_role_lower in _TOOL_CALL_TYPES:
        cid = top_call_id or (str(obj.get("id")).strip() if isinstance(obj.get("id"), str) and obj.get("id").strip() else "")
        if cid:
            tool_calls.append({"call_id": cid, "tool_name": str(top_name or "")})

    if raw_type_lower in _TOOL_RESULT_TYPES or raw_role_lower in _TOOL_RESULT_TYPES:
        if top_call_id:
            tool_results.append(top_call_id)

    # Check OpenAI-style `tool_calls` list on assistant records
    tc_list = obj.get("tool_calls")
    if not tc_list and isinstance(obj.get("message"), dict):
        tc_list = obj["message"].get("tool_calls")
    if isinstance(tc_list, list):
        for tc in tc_list:
            if isinstance(tc, dict):
                cid = str(tc.get("id") or tc.get("call_id") or "").strip()
                tname = ""
                if isinstance(tc.get("function"), dict):
                    tname = str(tc["function"].get("name") or "")
                tname = tname or str(tc.get("name") or "")
                if cid:
                    tool_calls.append({"call_id": cid, "tool_name": tname})

    # Check Anthropic/Claude-style `content` block arrays
    content_candidates: list[Any] = [obj.get("content")]
    if isinstance(obj.get("message"), dict):
        content_candidates.append(obj["message"].get("content"))
    if isinstance(obj.get("payload"), dict):
        content_candidates.append(obj["payload"].get("content"))

    for cand in content_candidates:
        if isinstance(cand, list):
            for block in cand:
                if not isinstance(block, dict):
                    continue
                btype = str(block.get("type") or "").lower()
                if btype in _TOOL_CALL_TYPES:
                    cid = str(block.get("id") or block.get("call_id") or block.get("tool_use_id") or "").strip()
                    tname = str(block.get("name") or "").strip()
                    if cid:
                        tool_calls.append({"call_id": cid, "tool_name": tname})
                elif btype in _TOOL_RESULT_TYPES:
                    cid = str(block.get("tool_use_id") or block.get("tool_call_id") or block.get("call_id") or "").strip()
                    if cid:
                        tool_results.append(cid)

    # Deduplicate while preserving order
    seen_tc: set[str] = set()
    uniq_calls: list[dict[str, str]] = []
    for tc in tool_calls:
        cid = tc["call_id"]
        if cid not in seen_tc:
            seen_tc.add(cid)
            uniq_calls.append(tc)

    seen_tr: set[str] = set()
    uniq_results: list[str] = []
    for cid in tool_results:
        if cid not in seen_tr:
            seen_tr.add(cid)
            uniq_results.append(cid)

    return uniq_calls, uniq_results


def _normalize_record(line_no: int, byte_len: int, obj: dict[str, Any], max_preview_chars: int = 200) -> dict[str, Any]:
    nested_msg = obj.get("message") if isinstance(obj.get("message"), dict) else None
    nested_payload = obj.get("payload") if isinstance(obj.get("payload"), dict) else None
    nested_meta = obj.get("metadata") if isinstance(obj.get("metadata"), dict) else None

    raw_type = ""
    for key in _TYPE_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            raw_type = val.strip()
            break
    if not raw_type and nested_payload:
        for key in _TYPE_KEYS:
            val = nested_payload.get(key)
            if isinstance(val, str) and val.strip():
                raw_type = val.strip()
                break

    raw_role = ""
    for key in _ROLE_KEYS:
        val = obj.get(key)
        if isinstance(val, str) and val.strip():
            raw_role = val.strip()
            break
    if not raw_role and nested_msg:
        for key in _ROLE_KEYS:
            val = nested_msg.get(key)
            if isinstance(val, str) and val.strip():
                raw_role = val.strip()
                break
    if not raw_role and nested_payload:
        for key in _ROLE_KEYS:
            val = nested_payload.get(key)
            if isinstance(val, str) and val.strip():
                raw_role = val.strip()
                break

    raw_type_lower = raw_type.lower()
    raw_role_lower = raw_role.lower()
    raw_level_lower = str(obj.get("level") or obj.get("severity") or "").strip().lower()

    has_error_field = any(_is_truthy_error_field(obj.get(k)) for k in _ERROR_KEYS)
    if not has_error_field and nested_payload:
        has_error_field = any(_is_truthy_error_field(nested_payload.get(k)) for k in _ERROR_KEYS)

    is_error = (
        raw_type_lower in _ERROR_TYPES
        or raw_role_lower in _ERROR_TYPES
        or raw_level_lower in _ERROR_LEVELS
        or has_error_field
    )

    if raw_role_lower in _ROLE_ALIASES:
        canonical_role = _ROLE_ALIASES[raw_role_lower]
    elif raw_type_lower in _ROLE_ALIASES:
        canonical_role = _ROLE_ALIASES[raw_type_lower]
    elif is_error:
        canonical_role = "error"
    else:
        canonical_role = raw_role_lower or raw_type_lower or "unknown"

    display_type = raw_type or raw_role or canonical_role

    # Timestamp extraction
    ts_sec: float | None = None
    containers = [obj]
    if nested_msg:
        containers.append(nested_msg)
    if nested_payload:
        containers.append(nested_payload)
    if nested_meta:
        containers.append(nested_meta)
    for container in containers:
        for key in _TS_KEYS:
            if key in container:
                parsed_ts = _parse_timestamp_value(container[key], prefer_ms=key.endswith("_ms"))
                if parsed_ts is not None:
                    ts_sec = parsed_ts
                    break
        if ts_sec is not None:
            break

    # Sequence extraction
    seq: int | None = None
    for container in (obj, nested_payload, nested_meta):
        if not container:
            continue
        for key in _SEQ_KEYS:
            if key in container:
                parsed_seq = _parse_seq_value(container[key])
                if parsed_seq is not None:
                    seq = parsed_seq
                    break
        if seq is not None:
            break

    # Preview extraction (error text first if error record has explicit error payload)
    raw_text = ""
    if is_error:
        for k in _ERROR_KEYS:
            if _is_truthy_error_field(obj.get(k)):
                raw_text = _extract_text_from_value(obj[k])
                if raw_text:
                    break
    if not raw_text:
        for k in _TEXT_KEYS:
            if k in obj and obj[k] not in (None, "", []):
                raw_text = _extract_text_from_value(obj[k])
                if raw_text:
                    break
    if not raw_text and nested_payload:
        for k in _TEXT_KEYS:
            if k in nested_payload and nested_payload[k] not in (None, "", []):
                raw_text = _extract_text_from_value(nested_payload[k])
                if raw_text:
                    break

    tool_calls, tool_results = _extract_tool_events(obj, raw_type_lower, raw_role_lower)
    primary_call_id = (
        tool_calls[0]["call_id"]
        if tool_calls
        else (tool_results[0] if tool_results else None)
    )

    return {
        "line": line_no,
        "bytes": byte_len,
        "oversized": byte_len > OVERSIZED_LINE_BYTES,
        "seq": seq,
        "ts_sec": ts_sec,
        "ts": _format_iso_utc(ts_sec),
        "role": canonical_role,
        "type": display_type,
        "is_error": is_error,
        "call_id": primary_call_id,
        "tool_calls": tool_calls,
        "tool_results": tool_results,
        "preview": _compact_preview(raw_text, max_chars=max_preview_chars),
    }


def _looks_truncated_json(text: str, err: json.JSONDecodeError) -> bool:
    stripped = text.strip()
    if not stripped:
        return False
    msg_lower = err.msg.lower()
    if any(tok in msg_lower for tok in ("unterminated", "expecting value", "expecting ','", "expecting ':'", "expecting property name")):
        if stripped[0] in "{[\"":
            return True
    if stripped[0] == "{" and not stripped.endswith("}"):
        return True
    if stripped[0] == "[" and not stripped.endswith("]"):
        return True
    return False


def _load_session(path: Path, max_preview_chars: int = 200) -> dict[str, Any]:
    """Stream and normalize a JSONL session log."""
    total_lines = 0
    blank_lines = 0
    last_non_empty_line = 0
    records: list[dict[str, Any]] = []
    malformed: list[dict[str, Any]] = []
    oversized: list[dict[str, Any]] = []

    with path.open("rb") as fh:
        for raw_bytes in fh:
            total_lines += 1
            stripped_bytes = raw_bytes.rstrip(b"\r\n")
            byte_len = len(stripped_bytes)
            if byte_len > OVERSIZED_LINE_BYTES:
                oversized.append({"line": total_lines, "bytes": byte_len})
            text = stripped_bytes.decode("utf-8", errors="replace")
            if not text.strip():
                blank_lines += 1
                continue
            last_non_empty_line = total_lines
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError as exc:
                malformed.append(
                    {
                        "line": total_lines,
                        "bytes": byte_len,
                        "reason": exc.msg,
                        "truncated_candidate": _looks_truncated_json(text, exc),
                        "preview": _compact_preview(text, max_chars=min(max_preview_chars, 200)),
                    }
                )
                continue
            if not isinstance(parsed, dict):
                malformed.append(
                    {
                        "line": total_lines,
                        "bytes": byte_len,
                        "reason": f"expected JSON object, got {type(parsed).__name__}",
                        "truncated_candidate": False,
                        "preview": _compact_preview(text, max_chars=min(max_preview_chars, 200)),
                    }
                )
                continue
            records.append(_normalize_record(total_lines, byte_len, parsed, max_preview_chars=max_preview_chars))

    for m in malformed:
        m["truncated_tail"] = bool(m["line"] == last_non_empty_line and m.get("truncated_candidate"))
        m.pop("truncated_candidate", None)

    return {
        "path": str(path),
        "total_lines": total_lines,
        "blank_lines": blank_lines,
        "non_empty_lines": total_lines - blank_lines,
        "records": records,
        "malformed": malformed,
        "oversized": oversized,
    }


def _brief_record(rec: dict[str, Any] | None) -> dict[str, Any] | None:
    if rec is None:
        return None
    return {
        "line": rec["line"],
        "seq": rec["seq"],
        "ts": rec["ts"],
        "role": rec["role"],
        "type": rec["type"],
        "preview": rec["preview"],
    }


def _analyze_sequence(records: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    seq_vals: list[int] = []
    seq_anomalies: list[dict[str, Any]] = []
    prev_seq: int | None = None
    prev_line: int | None = None
    for rec in records:
        seq = rec["seq"]
        if seq is None:
            continue
        seq_vals.append(seq)
        if prev_seq is not None:
            if seq > prev_seq + 1:
                seq_anomalies.append(
                    {
                        "kind": "seq_gap",
                        "severity": "medium",
                        "line": rec["line"],
                        "prev_line": prev_line,
                        "prev_seq": prev_seq,
                        "seq": seq,
                        "missing_count": seq - prev_seq - 1,
                        "ts": rec["ts"],
                    }
                )
            elif seq <= prev_seq:
                seq_anomalies.append(
                    {
                        "kind": "seq_regression",
                        "severity": "high" if seq < prev_seq else "medium",
                        "line": rec["line"],
                        "prev_line": prev_line,
                        "prev_seq": prev_seq,
                        "seq": seq,
                        "duplicate": seq == prev_seq,
                        "ts": rec["ts"],
                    }
                )
        prev_seq = seq
        prev_line = rec["line"]
    if not seq_vals:
        return None, seq_anomalies
    return {"min": min(seq_vals), "max": max(seq_vals), "count": len(seq_vals)}, seq_anomalies


def _find_unmatched_tool_calls(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    pending: dict[str, dict[str, Any]] = {}
    for rec in records:
        for tc in rec["tool_calls"]:
            cid = tc["call_id"]
            if cid not in pending:
                pending[cid] = {
                    "kind": "unmatched_tool_call",
                    "severity": "high",
                    "line": rec["line"],
                    "seq": rec["seq"],
                    "ts": rec["ts"],
                    "call_id": cid,
                    "tool_name": tc["tool_name"] or None,
                    "preview": rec["preview"],
                }
        for rid in rec["tool_results"]:
            pending.pop(rid, None)
    return list(pending.values())


def _compute_tail_state(records: list[dict[str, Any]]) -> tuple[dict[str, Any] | None, dict[str, Any] | None, bool]:
    last_user_idx = -1
    last_assistant_idx = -1
    for idx, rec in enumerate(records):
        if rec["role"] == "user":
            last_user_idx = idx
        elif rec["role"] == "assistant":
            last_assistant_idx = idx
    last_user = records[last_user_idx] if last_user_idx >= 0 else None
    last_assistant = records[last_assistant_idx] if last_assistant_idx >= 0 else None
    unanswered_tail = last_user_idx >= 0 and last_user_idx > last_assistant_idx
    return last_user, last_assistant, unanswered_tail


def run_summary(path: Path) -> dict[str, Any]:
    session = _load_session(path)
    records = session["records"]
    role_counts: collections.Counter[str] = collections.Counter()
    type_counts: collections.Counter[str] = collections.Counter()
    ts_vals: list[float] = []
    error_count = 0

    for rec in records:
        role_counts[rec["role"]] += 1
        type_counts[rec["type"]] += 1
        if rec["ts_sec"] is not None:
            ts_vals.append(rec["ts_sec"])
        if rec["is_error"]:
            error_count += 1

    seq_range, seq_anomalies = _analyze_sequence(records)
    seq_gap_count = sum(1 for a in seq_anomalies if a["kind"] == "seq_gap")
    seq_regression_count = sum(1 for a in seq_anomalies if a["kind"] == "seq_regression")
    last_user, last_assistant, unanswered_tail = _compute_tail_state(records)
    unmatched_calls = _find_unmatched_tool_calls(records)

    start_ts_sec = min(ts_vals) if ts_vals else None
    end_ts_sec = max(ts_vals) if ts_vals else None
    duration_s = round(end_ts_sec - start_ts_sec, 3) if (start_ts_sec is not None and end_ts_sec is not None) else None

    return {
        "status": "pass",
        "command": "summary",
        "path": session["path"],
        "total_lines": session["total_lines"],
        "non_empty_lines": session["non_empty_lines"],
        "blank_lines": session["blank_lines"],
        "parsed_records": len(records),
        "malformed_line_count": len(session["malformed"]),
        "malformed_lines": [m["line"] for m in session["malformed"]],
        "malformed_details": session["malformed"],
        "start_ts": _format_iso_utc(start_ts_sec),
        "end_ts": _format_iso_utc(end_ts_sec),
        "duration_s": duration_s,
        "role_counts": dict(sorted(role_counts.items())),
        "type_counts": dict(sorted(type_counts.items())),
        "seq_range": seq_range,
        "seq_gap_count": seq_gap_count,
        "seq_regression_count": seq_regression_count,
        "last_user": _brief_record(last_user),
        "last_assistant": _brief_record(last_assistant),
        "unanswered_tail": unanswered_tail,
        "error_count": error_count,
        "unmatched_tool_calls_count": len(unmatched_calls),
        "oversized_line_count": len(session["oversized"]),
        "oversized_lines": session["oversized"],
    }


def run_timeline(
    path: Path,
    tail: int | None,
    types_filter: set[str] | None,
    max_chars: int,
) -> dict[str, Any]:
    session = _load_session(path, max_preview_chars=max_chars)
    filtered: list[dict[str, Any]] = []
    for rec in session["records"]:
        if types_filter:
            candidates = {rec["role"].lower(), rec["type"].lower()}
            if rec["is_error"]:
                candidates.add("error")
            if not (candidates & types_filter):
                continue
        filtered.append(rec)

    if tail is not None and tail >= 0:
        selected = filtered[-tail:] if tail > 0 else []
    else:
        selected = filtered

    entries: list[dict[str, Any]] = []
    prev_ts: float | None = None
    for rec in selected:
        delta_s: float | None = None
        if rec["ts_sec"] is not None:
            if prev_ts is not None:
                delta_s = round(rec["ts_sec"] - prev_ts, 3)
            prev_ts = rec["ts_sec"]
        entry: dict[str, Any] = {
            "line": rec["line"],
            "seq": rec["seq"],
            "ts": rec["ts"],
            "delta_s": delta_s,
            "role": rec["role"],
            "type": rec["type"],
            "is_error": rec["is_error"],
            "preview": rec["preview"],
        }
        if rec["call_id"]:
            entry["call_id"] = rec["call_id"]
        entries.append(entry)

    return {
        "status": "pass",
        "command": "timeline",
        "path": session["path"],
        "total_records": len(session["records"]),
        "matched_records": len(filtered),
        "returned_count": len(entries),
        "tail": tail,
        "types_filter": sorted(types_filter) if types_filter else [],
        "max_chars": max_chars,
        "entries": entries,
    }


def run_anomalies(path: Path, stale_sec: float) -> dict[str, Any]:
    session = _load_session(path)
    records = session["records"]
    anomalies: list[dict[str, Any]] = []

    # 1. Malformed / truncated JSON lines
    for m in session["malformed"]:
        kind = "truncated_tail" if m.get("truncated_tail") else "malformed_json_line"
        anomalies.append(
            {
                "kind": kind,
                "severity": "high",
                "line": m["line"],
                "reason": m["reason"],
                "is_truncated_tail": bool(m.get("truncated_tail")),
                "preview": m["preview"],
            }
        )

    # 2. Sequence gaps & regressions
    _, seq_anomalies = _analyze_sequence(records)
    anomalies.extend(seq_anomalies)

    # 3. Latency stalls between user prompt and subsequent assistant reply
    pending_user: dict[str, Any] | None = None
    for rec in records:
        if rec["role"] == "user":
            pending_user = rec
        elif rec["role"] == "assistant" and pending_user is not None:
            if pending_user["ts_sec"] is not None and rec["ts_sec"] is not None:
                delta = rec["ts_sec"] - pending_user["ts_sec"]
                if delta > stale_sec:
                    anomalies.append(
                        {
                            "kind": "latency_stall",
                            "severity": "medium",
                            "line": rec["line"],
                            "user_line": pending_user["line"],
                            "delta_s": round(delta, 3),
                            "stale_sec": stale_sec,
                            "user_ts": pending_user["ts"],
                            "reply_ts": rec["ts"],
                            "preview": rec["preview"],
                        }
                    )
            pending_user = None

    # 4. Unanswered user tail
    last_user, _, unanswered_tail = _compute_tail_state(records)
    if unanswered_tail and last_user is not None:
        anomalies.append(
            {
                "kind": "unanswered_user_tail",
                "severity": "high",
                "line": last_user["line"],
                "seq": last_user["seq"],
                "ts": last_user["ts"],
                "preview": last_user["preview"],
            }
        )

    # 5. Error records
    for rec in records:
        if rec["is_error"]:
            anomalies.append(
                {
                    "kind": "error_record",
                    "severity": "high",
                    "line": rec["line"],
                    "seq": rec["seq"],
                    "ts": rec["ts"],
                    "role": rec["role"],
                    "type": rec["type"],
                    "preview": rec["preview"],
                }
            )

    # 6. Unmatched tool calls
    anomalies.extend(_find_unmatched_tool_calls(records))

    counts_by_kind = dict(sorted(collections.Counter(a["kind"] for a in anomalies).items()))
    return {
        "status": "pass",
        "command": "anomalies",
        "path": session["path"],
        "stale_sec": stale_sec,
        "has_anomalies": len(anomalies) > 0,
        "anomaly_count": len(anomalies),
        "counts_by_kind": counts_by_kind,
        "anomalies": anomalies,
    }


def _extract_log_timestamp(line: str, fallback_year: int) -> float | None:
    stripped = line.strip()
    if not stripped:
        return None
    if stripped.startswith("{"):
        try:
            obj = json.loads(stripped)
        except json.JSONDecodeError:
            obj = None
        if isinstance(obj, dict):
            for key in _TS_KEYS:
                if key in obj:
                    ts = _parse_timestamp_value(obj[key], prefer_ms=key.endswith("_ms"))
                    if ts is not None:
                        return ts

    m_iso = _LOG_ISO_RE.search(stripped)
    if m_iso:
        ts = _parse_iso_timestamp(m_iso.group(1))
        if ts is not None:
            return ts

    m_android = _LOG_ANDROID_RE.match(stripped)
    if m_android:
        ts = _parse_iso_timestamp(f"{fallback_year}-{m_android.group(1)}")
        if ts is not None:
            return ts

    m_syslog = _LOG_SYSLOG_RE.match(stripped)
    if m_syslog:
        parts = m_syslog.group(1).split()
        if len(parts) == 3 and parts[0] in _MONTH_ABBR:
            month = _MONTH_ABBR[parts[0]]
            day = int(parts[1])
            try:
                h, mi, s = (int(x) for x in parts[2].split(":"))
                return dt.datetime(fallback_year, month, day, h, mi, s, tzinfo=dt.timezone.utc).timestamp()
            except ValueError:
                return None

    m_epoch = _LOG_EPOCH_PREFIX_RE.match(stripped)
    if m_epoch:
        try:
            return _epoch_to_seconds(float(m_epoch.group(1)))
        except ValueError:
            return None

    return None


def _choose_anchor(records: list[dict[str, Any]]) -> tuple[float | None, str]:
    last_user, _, unanswered_tail = _compute_tail_state(records)
    if unanswered_tail and last_user is not None and last_user["ts_sec"] is not None:
        return last_user["ts_sec"], f"unanswered_last_user:line_{last_user['line']}"
    for rec in reversed(records):
        if rec["is_error"] and rec["ts_sec"] is not None:
            return rec["ts_sec"], f"last_error:line_{rec['line']}"
    if last_user is not None and last_user["ts_sec"] is not None:
        return last_user["ts_sec"], f"last_user:line_{last_user['line']}"
    for rec in reversed(records):
        if rec["ts_sec"] is not None:
            return rec["ts_sec"], f"session_end:line_{rec['line']}"
    return None, "none"


def run_correlate(
    session_path: Path,
    log_path: Path,
    window_sec: float,
    max_lines: int,
) -> dict[str, Any]:
    session = _load_session(session_path)
    anchor_ts, anchor_source = _choose_anchor(session["records"])
    fallback_year = (
        dt.datetime.fromtimestamp(anchor_ts, tz=dt.timezone.utc).year
        if anchor_ts is not None
        else dt.datetime.now(tz=dt.timezone.utc).year
    )

    matched_lines: list[dict[str, Any]] = []
    tail_ring: collections.deque[dict[str, Any]] = collections.deque(maxlen=max(max_lines, 0))
    total_log_lines = 0
    window_start = (anchor_ts - window_sec) if anchor_ts is not None else None
    window_end = (anchor_ts + window_sec) if anchor_ts is not None else None

    with log_path.open("rb") as fh:
        for raw_bytes in fh:
            total_log_lines += 1
            text = raw_bytes.rstrip(b"\r\n").decode("utf-8", errors="replace")
            if not text.strip():
                continue
            log_ts = _extract_log_timestamp(text, fallback_year=fallback_year)
            entry = {
                "log_line": total_log_lines,
                "ts": _format_iso_utc(log_ts),
                "offset_s": round(log_ts - anchor_ts, 3) if (log_ts is not None and anchor_ts is not None) else None,
                "text": _compact_preview(text, max_chars=500),
            }
            if max_lines > 0:
                tail_ring.append(entry)
            if anchor_ts is not None and log_ts is not None and window_start is not None and window_end is not None:
                if window_start <= log_ts <= window_end:
                    matched_lines.append(entry)

    if anchor_ts is not None and matched_lines:
        total_matched = len(matched_lines)
        truncated = total_matched > max_lines
        selected = matched_lines[-max_lines:] if max_lines > 0 else []
        mode = "timestamp_window"
    else:
        selected = list(tail_ring)
        total_matched = len(selected)
        truncated = total_log_lines > len(selected) and len(selected) == max_lines
        mode = "tail_fallback"

    return {
        "status": "pass",
        "command": "correlate",
        "session_path": session["path"],
        "log_path": str(log_path),
        "mode": mode,
        "anchor_source": anchor_source,
        "anchor_ts": _format_iso_utc(anchor_ts),
        "window_sec": window_sec,
        "window_start": _format_iso_utc(window_start),
        "window_end": _format_iso_utc(window_end),
        "total_log_lines": total_log_lines,
        "total_matched": total_matched,
        "returned_count": len(selected),
        "truncated": truncated,
        "lines": selected,
    }


def _emit_error(code: str, message: str, json_mode: bool, path: str | None = None) -> int:
    if json_mode:
        payload: dict[str, Any] = {
            "status": "fail",
            "error": code,
            "message": message,
        }
        if path is not None:
            payload["path"] = path
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        print(f"error [{code}]: {message}", file=sys.stderr)
    return EXIT_FAIL


def _print_text_summary(res: dict[str, Any]) -> None:
    print(f"Session: {res['path']}")
    print(
        f"Lines: {res['total_lines']} (parsed={res['parsed_records']}, "
        f"blank={res['blank_lines']}, malformed={res['malformed_line_count']}, "
        f"oversized={res['oversized_line_count']})"
    )
    print(f"Window: {res['start_ts']} -> {res['end_ts']} (duration_s={res['duration_s']})")
    print(f"Roles: {res['role_counts']}")
    print(
        f"Seq: {res['seq_range']} (gaps={res['seq_gap_count']}, "
        f"regressions={res['seq_regression_count']})"
    )
    print(
        f"Errors: {res['error_count']} | Unmatched tool calls: {res['unmatched_tool_calls_count']} "
        f"| Unanswered tail: {res['unanswered_tail']}"
    )


def _print_text_timeline(res: dict[str, Any]) -> None:
    for e in res["entries"]:
        seq_s = f"#{e['seq']}" if e["seq"] is not None else "#-"
        delta_s = f"+{e['delta_s']}s" if e["delta_s"] is not None else "+-"
        err_s = " [ERR]" if e["is_error"] else ""
        print(f"L{e['line']} {seq_s} {e['ts'] or '-'} ({delta_s}) [{e['role']}/{e['type']}]{err_s}: {e['preview']}")


def _print_text_anomalies(res: dict[str, Any]) -> None:
    print(f"Anomalies: {res['anomaly_count']} ({res['counts_by_kind']})")
    for a in res["anomalies"]:
        print(f"- [{a['severity'].upper()}] {a['kind']} @ L{a.get('line', '-')}: {a.get('preview', a.get('reason', ''))}")


def _print_text_correlate(res: dict[str, Any]) -> None:
    print(
        f"Correlate mode={res['mode']} anchor={res['anchor_ts']} ({res['anchor_source']}) "
        f"matched={res['total_matched']} returned={res['returned_count']}"
    )
    for item in res["lines"]:
        off = f"{item['offset_s']:+.1f}s" if item["offset_s"] is not None else "n/a"
        print(f"L{item['log_line']} ({off}) {item['text']}")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="inspect_jsonl_session.py",
        description=(
            "Schema-agnostic, read-only JSONL session forensics CLI with secret redaction. "
            "Every subcommand supports --json for structured AI-native output."
        ),
        epilog="Pass --json on any subcommand (summary, timeline, anomalies, correlate) for machine-readable output.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_sum = sub.add_parser("summary", help="Summarize JSONL session counts, seq gaps, tail state, and warnings.")
    p_sum.add_argument("jsonl_path", help="Path to JSONL session log file.")
    p_sum.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_tl = sub.add_parser("timeline", help="Display chronological compact redacted timeline.")
    p_tl.add_argument("jsonl_path", help="Path to JSONL session log file.")
    p_tl.add_argument("--tail", type=int, default=None, help="Return only the last N matching entries.")
    p_tl.add_argument("--types", default="", help="Comma-separated roles/types to include (e.g. user,assistant,error).")
    p_tl.add_argument("--max-chars", type=int, default=200, help="Maximum preview characters per entry (default: 200).")
    p_tl.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_an = sub.add_parser("anomalies", help="Detect unanswered tail, truncated JSON, seq issues, stalls, errors, and unmatched tool calls.")
    p_an.add_argument("jsonl_path", help="Path to JSONL session log file.")
    p_an.add_argument("--stale-sec", type=float, default=60.0, help="Latency stall threshold in seconds (default: 60).")
    p_an.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_co = sub.add_parser("correlate", help="Extract timestamp-correlated (or tail fallback) redacted daemon log lines.")
    p_co.add_argument("jsonl_path", help="Path to JSONL session log file.")
    p_co.add_argument("--log", required=True, dest="log_path", help="Path to daemon/server log file.")
    p_co.add_argument("--window-sec", type=float, default=120.0, help="Correlation half-window in seconds (default: 120).")
    p_co.add_argument("--max-lines", type=int, default=80, help="Maximum correlated log lines to emit (default: 80).")
    p_co.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    json_mode = bool(getattr(args, "json", False))

    try:
        session_path = _validate_regular_file(args.jsonl_path, label="session")
        if args.command == "summary":
            result = run_summary(session_path)
            if json_mode:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_text_summary(result)
            return EXIT_OK

        if args.command == "timeline":
            if args.tail is not None and args.tail < 0:
                raise ForensicsInputError("invalid_argument", "--tail must be >= 0.")
            if args.max_chars <= 0:
                raise ForensicsInputError("invalid_argument", "--max-chars must be > 0.")
            types_filter = {t.strip().lower() for t in args.types.split(",") if t.strip()} or None
            result = run_timeline(session_path, tail=args.tail, types_filter=types_filter, max_chars=args.max_chars)
            if json_mode:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_text_timeline(result)
            return EXIT_OK

        if args.command == "anomalies":
            if args.stale_sec < 0:
                raise ForensicsInputError("invalid_argument", "--stale-sec must be >= 0.")
            result = run_anomalies(session_path, stale_sec=args.stale_sec)
            if json_mode:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_text_anomalies(result)
            return EXIT_OK

        if args.command == "correlate":
            if args.window_sec < 0:
                raise ForensicsInputError("invalid_argument", "--window-sec must be >= 0.")
            if args.max_lines < 0:
                raise ForensicsInputError("invalid_argument", "--max-lines must be >= 0.")
            log_path = _validate_regular_file(args.log_path, label="log")
            result = run_correlate(session_path, log_path=log_path, window_sec=args.window_sec, max_lines=args.max_lines)
            if json_mode:
                print(json.dumps(result, ensure_ascii=False, indent=2))
            else:
                _print_text_correlate(result)
            return EXIT_OK

        raise ForensicsInputError("unknown_command", f"Unsupported command: {args.command}")
    except ForensicsInputError as exc:
        return _emit_error(exc.code, exc.message, json_mode=json_mode, path=exc.path)
    except OSError as exc:
        return _emit_error("io_error", f"I/O failure: {exc}", json_mode=json_mode)


if __name__ == "__main__":
    raise SystemExit(main())
