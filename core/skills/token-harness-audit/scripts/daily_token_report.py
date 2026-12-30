#!/usr/bin/env python3
"""Deterministic cross-host daily token usage and subagent rollup reporter."""
# Owns: Read-only daily token rollups across Antigravity, Claude Code, Codex, and PobBot JSONL logs.
# Does Not Own: RPC polling, session mutation, Vault I/O, pricing estimation, or agent roster edits.
# Invariants: uncached + cache_read + cache_write == total_prompt; cache_hit_rate in [0.0, 1.0]; fail-closed I/O & redaction.

from __future__ import annotations

import argparse
import datetime as dt
import errno
import json
import os
import re
import stat
import sys
from collections import deque
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants, Patterns & Redaction
# ---------------------------------------------------------------------------

UUID_PATTERN = r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
UUID_FULL_RE = re.compile(rf"^{UUID_PATTERN}$")
DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
TZ_OFFSET_RE = re.compile(r"^([+-])(\d{2}):(\d{2})$")
_USER_REQ_OPEN = "<USER_REQUEST>"
_USER_REQ_CLOSE = "</USER_REQUEST>"

# Anchored spawn regex: matches only Antigravity's subagent creation header on GENERIC steps.
# Never matches `sender=<uuid>` or arbitrary stdout/command output containing UUIDs.
SPAWNED_SUBAGENT_RE = re.compile(
    r"^(?:Created At: [^\n]*\n(?:Completed At: [^\n]*\n)?)?"
    r'Created the following subagent:\s*\{\s*"conversationId"\s*:\s*"('
    + UUID_PATTERN
    + r')"',
)

DEFAULT_TZ_OFFSET = "+08:00"
DEFAULT_TOP_MODELS = 3
DEFAULT_LOW_CACHE_MIN_TOKENS = 5_000_000
DEFAULT_LOW_CACHE_MIN_HIT_RATE = 0.90

_ANSI_RE = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_BIDI_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069\u200e\u200f]")
_CTRL_WS_RE = re.compile(r"[\t\r\n]+")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]")

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (
        re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"),
        "[REDACTED_PEM]",
    ),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PEM_HEADER]"),
    (re.compile(r"\b([A-Za-z][A-Za-z0-9+.-]*://[^/\s:@]+:)([^@\s/]+)@"), r"\1[REDACTED]@"),
    (re.compile(r"(?i)\b(mailto:[^/\s:@]+:)([^@\s/]+)@"), r"\1[REDACTED]@"),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), r"\1 [REDACTED_TOKEN]"),
    (re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|credential)"
            r"\s*([:=])\s*['\"]?([^\s'\",;}{]{4,})['\"]?"
        ),
        r"\1\2[REDACTED]",
    ),
]

_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'`,;)]+")
_WIN_HOME_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\\s\"'`,;)]+")
_POBBOT_USAGE_TYPES = frozenset({"usage", "token_usage", "llm_usage", "assistant", "turn"})


class ReportInputError(Exception):
    """Fail-closed error for invalid CLI flags, dates, offsets, or unsafe paths."""


def redact_text(value: str, max_chars: int = 160) -> str:
    """Strip ANSI/control/BiDi chars, redact credentials and home prefixes, and normalize whitespace."""
    if not value:
        return ""
    out = _ANSI_RE.sub("", value)
    out = _BIDI_RE.sub("", out)
    out = _CTRL_WS_RE.sub(" ", out)
    out = _CTRL_RE.sub("", out)
    home_dir = os.environ.get("HOME", "")
    if home_dir and home_dir != "/":
        out = out.replace(home_dir, "$HOME")
    out = _HOME_PATH_RE.sub("$HOME", out)
    out = _WIN_HOME_PATH_RE.sub("$HOME", out)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    out = " ".join(out.split())
    if max_chars > 0 and len(out) > max_chars:
        out = out[: max(0, max_chars - 3)] + "..."
    return out


def _extract_user_request(text: str) -> str:
    """Extract inner <USER_REQUEST>...</USER_REQUEST> content in O(N) without regex backtracking."""
    start = text.find(_USER_REQ_OPEN)
    if start == -1:
        return text
    inner_start = start + len(_USER_REQ_OPEN)
    end = text.find(_USER_REQ_CLOSE, inner_start)
    if end == -1:
        return text
    return text[inner_start:end].strip()


# ---------------------------------------------------------------------------
# Validation & Safe I/O Helpers
# ---------------------------------------------------------------------------

def parse_tz_offset(tz_str: str) -> tuple[str, dt.timezone]:
    """Parse strict +/-HH:MM offset within [-14:00, +14:00]."""
    text = (tz_str or "").strip()
    m = TZ_OFFSET_RE.match(text)
    if not m:
        raise ReportInputError(f"Invalid --tz-offset '{redact_text(text, 32)}': expected +/-HH:MM.")
    sign_ch, hh_s, mm_s = m.groups()
    hh, mm = int(hh_s), int(mm_s)
    if mm >= 60 or hh > 14 or (hh == 14 and mm > 0):
        raise ReportInputError(f"Out-of-range --tz-offset '{text}': must be within -14:00..+14:00.")
    sign = 1 if sign_ch == "+" else -1
    delta = dt.timedelta(hours=sign * hh, minutes=sign * mm)
    return text, dt.timezone(delta)


def validate_date(date_str: str | None, tz: dt.timezone) -> str:
    """Validate strict YYYY-MM-DD calendar date; default to today in target timezone."""
    if date_str is None:
        return dt.datetime.now(tz).strftime("%Y-%m-%d")
    text = date_str.strip()
    if not DATE_RE.match(text):
        raise ReportInputError(f"Invalid --date '{redact_text(text, 32)}': expected YYYY-MM-DD.")
    try:
        dt.datetime.strptime(text, "%Y-%m-%d")
    except ValueError as exc:
        raise ReportInputError(f"Invalid calendar date '{text}': {exc}") from exc
    return text


def validate_root_dir(path_str: str) -> Path:
    """Fail-closed check rejecting empty, null byte, traversal, symlink, missing, or non-dir paths."""
    if not path_str or "\x00" in path_str:
        raise ReportInputError("Root path is empty or contains invalid null byte.")
    raw = Path(path_str).expanduser()
    if ".." in raw.parts:
        raise ReportInputError(f"Path traversal '..' is not allowed: {redact_text(path_str, 200)}")
    try:
        st = os.lstat(raw)
    except OSError as exc:
        raise ReportInputError(
            f"Root directory cannot be accessed: {redact_text(path_str, 200)} ({exc.strerror or exc})"
        ) from exc
    if stat.S_ISLNK(st.st_mode):
        raise ReportInputError(f"Symlink root rejected (fail-closed): {redact_text(path_str, 200)}")
    if not stat.S_ISDIR(st.st_mode):
        raise ReportInputError(f"Root path is not a directory: {redact_text(path_str, 200)}")
    return raw


def _is_safe_regular_file(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode) and not stat.S_ISLNK(st.st_mode)


def _is_symlink(path: Path) -> bool:
    try:
        return stat.S_ISLNK(os.lstat(path).st_mode)
    except OSError:
        return False


def _default_roots_for_source(source: str) -> list[tuple[str, Path]]:
    home = Path.home()
    mapping: dict[str, list[Path]] = {
        "antigravity": [
            home / ".gemini" / "antigravity" / "brain",
            home / ".gemini" / "antigravity-cli" / "brain",
        ],
        "claude": [home / ".claude" / "projects"],
        "codex": [home / ".codex" / "sessions"],
        "pobbot": [home / ".pobbot" / "sessions"],
    }
    sources = list(mapping.keys()) if source == "auto" else [source]
    out: list[tuple[str, Path]] = []
    for src in sources:
        for p in mapping.get(src, []):
            out.append((src, p))
    return out


def safe_nonneg_int(value: Any) -> int:
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    if isinstance(value, float):
        return int(value) if value > 0 else 0
    if isinstance(value, str):
        try:
            n = int(value.strip())
            return n if n > 0 else 0
        except ValueError:
            return 0
    return 0


def _is_invalid_numeric(value: Any) -> bool:
    if value is None or isinstance(value, (int, float)):
        return isinstance(value, bool)
    if isinstance(value, str):
        try:
            int(value.strip())
            return False
        except ValueError:
            return True
    return True


def parse_timestamp_date(raw: Any, tz: dt.timezone) -> str | None:
    """Parse ISO-8601 strings or epoch s/ms/us/ns numbers into YYYY-MM-DD in tz."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        if val > 1e16:
            val /= 1e9
        elif val > 1e13:
            val /= 1e6
        elif val > 1e11:
            val /= 1e3
        try:
            return dt.datetime.fromtimestamp(val, tz=dt.timezone.utc).astimezone(tz).strftime("%Y-%m-%d")
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            return None
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            parsed = dt.datetime.fromisoformat(text)
        except ValueError:
            return None
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(tz).strftime("%Y-%m-%d")
    return None


def _open_regular_file_nofollow(path: Path):
    """Open a regular file with O_NOFOLLOW and verify S_ISREG on the opened file descriptor."""
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(errno.EINVAL, "Non-regular file rejected", str(path))
        return os.fdopen(fd, "r", encoding="utf-8", errors="replace")
    except Exception:
        os.close(fd)
        raise


def iter_jsonl_stream(path: Path) -> Iterator[dict[str, Any]]:
    """Stream JSONL dict objects line-by-line via O_NOFOLLOW without loading the file into RAM."""
    with _open_regular_file_nofollow(path) as fh:
        for line in fh:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                continue
            if isinstance(obj, dict):
                yield obj


def _peek_format(path: Path, limit: int = 100) -> tuple[bool, str | None]:
    """Peek up to `limit` JSONL records to detect format without buffering the full file."""
    sample: list[dict[str, Any]] = []
    for rec in iter_jsonl_stream(path):
        sample.append(rec)
        if len(sample) >= limit:
            break
    if not sample:
        return False, None
    return True, detect_format(sample)


# ---------------------------------------------------------------------------
# Token Bucket Math
# ---------------------------------------------------------------------------

def empty_bucket() -> dict[str, Any]:
    return {
        "turns": 0,
        "uncached_input": 0,
        "cache_read": 0,
        "cache_write": 0,
        "output_tokens": 0,
        "total_prompt": 0,
        "total_tokens": 0,
        "active_billable": 0,
        "cache_hit_rate": 0.0,
    }


def add_to_bucket(
    bucket: dict[str, Any],
    uncached: int,
    cache_read: int,
    cache_write: int,
    output: int,
    turns: int = 1,
) -> None:
    bucket["turns"] += turns
    bucket["uncached_input"] += uncached
    bucket["cache_read"] += cache_read
    bucket["cache_write"] += cache_write
    bucket["output_tokens"] += output


def merge_bucket(dst: dict[str, Any], src: dict[str, Any]) -> None:
    dst["turns"] += src["turns"]
    dst["uncached_input"] += src["uncached_input"]
    dst["cache_read"] += src["cache_read"]
    dst["cache_write"] += src["cache_write"]
    dst["output_tokens"] += src["output_tokens"]


def finalize_bucket(bucket: dict[str, Any]) -> dict[str, Any]:
    uncached = int(bucket["uncached_input"])
    cache_read = int(bucket["cache_read"])
    cache_write = int(bucket["cache_write"])
    output = int(bucket["output_tokens"])
    total_prompt = uncached + cache_read + cache_write
    total_tokens = total_prompt + output
    active_billable = uncached + cache_write + output
    hit_rate = min(1.0, max(0.0, cache_read / total_prompt)) if total_prompt > 0 else 0.0
    return {
        "turns": int(bucket["turns"]),
        "uncached_input": uncached,
        "cache_read": cache_read,
        "cache_write": cache_write,
        "output_tokens": output,
        "total_prompt": total_prompt,
        "total_tokens": total_tokens,
        "active_billable": active_billable,
        "cache_hit_rate": round(hit_rate, 6),
    }


# ---------------------------------------------------------------------------
# Parsed Session Data Model
# ---------------------------------------------------------------------------

@dataclass
class ParsedSession:
    session_id: str
    source: str
    path: Path
    title: str = "(untitled)"
    bucket: dict[str, Any] = field(default_factory=empty_bucket)
    models: dict[str, int] = field(default_factory=dict)
    children: set[str] = field(default_factory=set)
    parent_hint: str | None = None
    is_subagent_file: bool = False
    has_user_input: bool = False
    has_estimated_data: bool = False
    bridge_acp_ids: set[str] = field(default_factory=set)
    active_on_date_without_usage: bool = False


# ---------------------------------------------------------------------------
# Format Detection & Per-Host Parsers
# ---------------------------------------------------------------------------

def detect_format(records: list[dict[str, Any]]) -> str | None:
    for rec in records[:100]:
        rtype = rec.get("type")
        if rtype in ("meta", "binding") and ("acp_session_id" in rec or "session_id" in rec):
            return "pobbot"
        if rtype in ("usage", "token_usage", "llm_usage"):
            return "pobbot"
        if rtype in ("PLANNER_RESPONSE", "USER_INPUT", "GENERIC", "SYSTEM_MESSAGE", "CHECKPOINT"):
            return "antigravity"
        if rtype == "assistant" and isinstance(rec.get("message"), dict) and "usage" in rec["message"]:
            return "claude"
        if rtype == "event_msg" and isinstance(rec.get("payload"), dict):
            ptype = rec["payload"].get("type")
            if ptype in ("token_count", "user_message"):
                return "codex"
        if rtype == "session_meta" and isinstance(rec.get("payload"), dict):
            return "codex"
        if rtype == "token_count" and isinstance(rec.get("info"), dict):
            return "codex"
    for rec in records[:100]:
        if any(k in rec for k in ("prompt_tokens", "completion_tokens")):
            return "pobbot"
    return None


def _clean_title(raw: Any) -> str:
    text = _extract_user_request(str(raw or "").strip())
    return redact_text(text, 120) or "(untitled)"


def _derive_antigravity_id(path: Path) -> str:
    if len(path.parents) >= 3 and path.parent.name == "logs" and path.parents[1].name == ".system_generated":
        candidate = path.parents[2].name
        if UUID_FULL_RE.match(candidate):
            return candidate.lower()
    stem = path.stem
    return stem.lower() if UUID_FULL_RE.match(stem) else stem


def _extract_ag_children(obj: dict[str, Any]) -> list[str]:
    children: list[str] = []
    if obj.get("type") == "GENERIC":
        content = obj.get("content")
        if isinstance(content, str) and "Created the following subagent" in content:
            m = SPAWNED_SUBAGENT_RE.match(content)
            if m:
                children.append(m.group(1).lower())
    for key in ("result", "tool_result"):
        payload = obj.get(key)
        if isinstance(payload, dict):
            cid = payload.get("conversationId")
            if isinstance(cid, str) and UUID_FULL_RE.match(cid):
                children.append(cid.lower())
    return children


def parse_antigravity(
    records: Iterable[dict[str, Any]],
    path: Path,
    target_date: str,
    tz: dt.timezone,
) -> ParsedSession:
    sid = _derive_antigravity_id(path)
    ps = ParsedSession(session_id=sid, source="antigravity", path=path)
    title_set = False

    for rec in records:
        rtype = rec.get("type")
        if not title_set and rtype == "USER_INPUT":
            ps.title = _clean_title(rec.get("content"))
            title_set = True
        if rtype == "USER_INPUT":
            ps.has_user_input = True

        for cid in _extract_ag_children(rec):
            if cid != sid:
                ps.children.add(cid)

        # Exclude CHECKPOINT snapshots so turn usage is never double-counted.
        if rtype != "PLANNER_RESPONSE" and rtype is not None:
            continue
        if not any(k in rec for k in ("input_tokens", "cache_read_tokens", "output_tokens")):
            continue

        ts_date = parse_timestamp_date(rec.get("created_at") or rec.get("timestamp"), tz)
        if ts_date != target_date:
            continue

        for k in ("input_tokens", "cache_read_tokens", "output_tokens"):
            if k in rec and _is_invalid_numeric(rec.get(k)):
                ps.has_estimated_data = True

        inp = safe_nonneg_int(rec.get("input_tokens"))
        cr = safe_nonneg_int(rec.get("cache_read_tokens"))
        out = safe_nonneg_int(rec.get("output_tokens"))
        step_total = inp + cr + out
        if step_total <= 0:
            continue

        add_to_bucket(ps.bucket, uncached=inp, cache_read=cr, cache_write=0, output=out)
        model_key = redact_text(str(rec.get("model") or "unknown"), 120) or "unknown"
        ps.models[model_key] = ps.models.get(model_key, 0) + step_total

    return ps


def parse_claude(
    records: Iterable[dict[str, Any]],
    path: Path,
    target_date: str,
    tz: dt.timezone,
) -> ParsedSession:
    is_sub = path.parent.name == "subagents"
    parent_hint: str | None = path.parent.parent.name if is_sub and len(path.parents) >= 2 else None
    sid = path.stem
    ps = ParsedSession(
        session_id=sid,
        source="claude",
        path=path,
        parent_hint=parent_hint,
        is_subagent_file=is_sub,
    )
    title_set = False

    for rec in records:
        rec_session_id = rec.get("sessionId")
        if isinstance(rec_session_id, str) and rec_session_id.strip():
            if is_sub and not parent_hint:
                parent_hint = rec_session_id.strip()
                ps.parent_hint = parent_hint
            elif not is_sub:
                sid = rec_session_id.strip()
                ps.session_id = sid

        if rec.get("isSidechain") is True and isinstance(rec_session_id, str) and rec_session_id.strip():
            ps.is_subagent_file = True
            ps.parent_hint = rec_session_id.strip()

        rtype = rec.get("type")
        if not title_set and rtype == "user":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            content = msg.get("content", rec.get("content", ""))
            if isinstance(content, list):
                content = " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
            ps.title = _clean_title(content)
            title_set = True

        if rtype != "assistant":
            continue
        msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
        usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
        if not usage:
            continue

        ts_date = parse_timestamp_date(rec.get("timestamp") or rec.get("created_at"), tz)
        if ts_date != target_date:
            continue

        for k in ("input_tokens", "cache_read_input_tokens", "cache_creation_input_tokens", "output_tokens"):
            if k in usage and _is_invalid_numeric(usage.get(k)):
                ps.has_estimated_data = True

        inp = safe_nonneg_int(usage.get("input_tokens"))
        cr = safe_nonneg_int(usage.get("cache_read_input_tokens"))
        cw = safe_nonneg_int(usage.get("cache_creation_input_tokens"))
        out = safe_nonneg_int(usage.get("output_tokens"))
        step_total = inp + cr + cw + out
        if step_total <= 0:
            continue

        add_to_bucket(ps.bucket, uncached=inp, cache_read=cr, cache_write=cw, output=out)
        model_key = redact_text(str(msg.get("model") or "claude"), 120) or "claude"
        ps.models[model_key] = ps.models.get(model_key, 0) + step_total

    return ps


def parse_codex(
    records: Iterable[dict[str, Any]],
    path: Path,
    target_date: str,
    tz: dt.timezone,
) -> ParsedSession:
    ps = ParsedSession(session_id=path.stem, source="codex", path=path)
    model_name = "codex"
    title_set = False
    saw_last_usage = False
    latest_total_on_date: tuple[int, int, int, str] | None = None

    for rec in records:
        rtype = rec.get("type")
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if rtype == "session_meta":
            if payload.get("id"):
                ps.session_id = str(payload["id"]).strip()
            if payload.get("model"):
                model_name = redact_text(str(payload["model"]), 120) or "codex"
            continue

        if not title_set and rtype == "event_msg" and payload.get("type") == "user_message":
            ps.title = _clean_title(payload.get("message"))
            title_set = True
            continue

        info: dict[str, Any] | None = None
        if rtype == "event_msg" and payload.get("type") == "token_count":
            if isinstance(payload.get("info"), dict):
                info = payload["info"]
        elif rtype == "token_count" and isinstance(rec.get("info"), dict):
            info = rec["info"]
        if not info:
            continue

        ts_date = parse_timestamp_date(rec.get("timestamp") or rec.get("created_at"), tz)
        last_usage = info.get("last_token_usage")
        total_usage = info.get("total_token_usage")

        if isinstance(total_usage, dict) and ts_date == target_date:
            t_in = safe_nonneg_int(total_usage.get("input_tokens"))
            t_cr = safe_nonneg_int(total_usage.get("cached_input_tokens"))
            t_out = safe_nonneg_int(total_usage.get("output_tokens"))
            latest_total_on_date = (t_in, t_cr, t_out, model_name)

        if isinstance(last_usage, dict):
            saw_last_usage = True
            if ts_date != target_date:
                continue
            for k in ("input_tokens", "cached_input_tokens", "output_tokens"):
                if k in last_usage and _is_invalid_numeric(last_usage.get(k)):
                    ps.has_estimated_data = True
            raw_in = safe_nonneg_int(last_usage.get("input_tokens"))
            cached_in = safe_nonneg_int(last_usage.get("cached_input_tokens"))
            uncached_in = max(0, raw_in - cached_in)
            out = safe_nonneg_int(last_usage.get("output_tokens"))
            step_total = uncached_in + cached_in + out
            if step_total <= 0:
                continue
            add_to_bucket(ps.bucket, uncached=uncached_in, cache_read=cached_in, cache_write=0, output=out)
            ps.models[model_name] = ps.models.get(model_name, 0) + step_total

    if not saw_last_usage and latest_total_on_date is not None:
        raw_in, cached_in, out, m_name = latest_total_on_date
        uncached_in = max(0, raw_in - cached_in)
        step_total = uncached_in + cached_in + out
        if step_total > 0:
            add_to_bucket(ps.bucket, uncached=uncached_in, cache_read=cached_in, cache_write=0, output=out)
            ps.models[m_name] = ps.models.get(m_name, 0) + step_total

    return ps


def parse_pobbot(
    records: Iterable[dict[str, Any]],
    path: Path,
    target_date: str,
    tz: dt.timezone,
) -> ParsedSession:
    ps = ParsedSession(session_id=path.stem, source="pobbot", path=path)
    title_set = False
    saw_activity_on_date = False

    for rec in records:
        rtype = rec.get("type")
        ts_raw = rec.get("ts_ms") or rec.get("created_at_ms") or rec.get("timestamp") or rec.get("created_at")
        ts_date = parse_timestamp_date(ts_raw, tz)
        if ts_date == target_date:
            saw_activity_on_date = True

        if rtype == "meta":
            if rec.get("session_id"):
                ps.session_id = str(rec["session_id"]).strip()
            acp_id = str(rec.get("acp_session_id") or "").strip().lower()
            if UUID_FULL_RE.match(acp_id):
                ps.bridge_acp_ids.add(acp_id)
            continue
        if rtype == "binding":
            acp_id = str(rec.get("acp_session_id") or "").strip().lower()
            if UUID_FULL_RE.match(acp_id):
                ps.bridge_acp_ids.add(acp_id)
            continue
        if not title_set and rtype == "user":
            ps.title = _clean_title(rec.get("text"))
            title_set = True
            continue

        usage_obj: dict[str, Any] | None = None
        if isinstance(rec.get("usage"), dict):
            usage_obj = rec["usage"]
        elif rtype in _POBBOT_USAGE_TYPES and any(
            k in rec for k in ("prompt_tokens", "input_tokens", "output_tokens", "completion_tokens")
        ):
            usage_obj = rec
        if usage_obj is None or ts_date != target_date:
            continue

        has_prompt_tokens = "prompt_tokens" in usage_obj
        has_cached_tokens = "cached_tokens" in usage_obj
        raw_in = safe_nonneg_int(usage_obj.get("prompt_tokens") if has_prompt_tokens else usage_obj.get("input_tokens"))
        cr = safe_nonneg_int(
            usage_obj.get("cached_tokens")
            if has_cached_tokens
            else (
                usage_obj.get("cache_read_tokens")
                if "cache_read_tokens" in usage_obj
                else usage_obj.get("cache_read_input_tokens")
            )
        )
        cw = safe_nonneg_int(
            usage_obj.get("cache_creation_tokens")
            if "cache_creation_tokens" in usage_obj
            else (
                usage_obj.get("cache_creation_input_tokens")
                if "cache_creation_input_tokens" in usage_obj
                else usage_obj.get("cache_write_tokens")
            )
        )
        out = safe_nonneg_int(
            usage_obj.get("output_tokens") if "output_tokens" in usage_obj else usage_obj.get("completion_tokens")
        )

        # OpenAI-style prompt_tokens / cached_tokens include cache_read in raw input.
        if has_prompt_tokens or (has_cached_tokens and "cache_read_tokens" not in usage_obj):
            uncached = max(0, raw_in - cr)
        else:
            uncached = raw_in

        step_total = uncached + cr + cw + out
        if step_total <= 0:
            continue

        add_to_bucket(ps.bucket, uncached=uncached, cache_read=cr, cache_write=cw, output=out)
        model_key = redact_text(str(rec.get("model") or usage_obj.get("model") or "pobbot"), 120) or "pobbot"
        ps.models[model_key] = ps.models.get(model_key, 0) + step_total

    if ps.bucket["turns"] == 0 and ps.bridge_acp_ids and saw_activity_on_date:
        ps.active_on_date_without_usage = True

    return ps


# ---------------------------------------------------------------------------
# Discovery & Rollup
# ---------------------------------------------------------------------------

def _discover_jsonl_files(root: Path, warnings: list[str]) -> list[Path]:
    found: list[Path] = []
    stack: list[Path] = [root]
    while stack:
        current = stack.pop()
        try:
            with os.scandir(current) as it:
                entries = sorted(it, key=lambda e: e.name)
        except OSError as exc:
            warnings.append(f"Skipped unreadable directory: {redact_text(str(current), 180)} ({exc.strerror or exc})")
            continue
        for entry in entries:
            p = Path(entry.path)
            if _is_symlink(p):
                warnings.append(f"Skipped symlink: {redact_text(str(p), 180)}")
                continue
            try:
                if entry.is_dir(follow_symlinks=False):
                    stack.append(p)
                elif entry.is_file(follow_symlinks=False) and p.suffix == ".jsonl":
                    if _is_safe_regular_file(p):
                        found.append(p)
            except OSError:
                continue
    return sorted(found)


def generate_report(
    date_str: str,
    tz_offset_str: str,
    tz: dt.timezone,
    source: str,
    root_arg: str | None,
    top_models: int,
    low_cache_min_tokens: int,
    low_cache_min_hit_rate: float,
) -> dict[str, Any]:
    warnings: list[str] = []
    candidate_roots: list[tuple[str, Path]] = []

    if root_arg is not None:
        validated = validate_root_dir(root_arg)
        candidate_roots.append((source, validated))
    else:
        for src_hint, default_path in _default_roots_for_source(source):
            if _is_symlink(default_path):
                warnings.append(f"Skipped symlink default root: {redact_text(str(default_path), 180)}")
                continue
            if default_path.is_dir():
                candidate_roots.append((src_hint, default_path))

    parsed_by_id: dict[str, ParsedSession] = {}
    all_parsed: list[ParsedSession] = []

    for src_hint, root_dir in candidate_roots:
        for path in _discover_jsonl_files(root_dir, warnings):
            try:
                has_records, detected = _peek_format(path)
            except OSError as exc:
                warnings.append(f"Skipped unreadable file: {redact_text(str(path), 180)} ({exc.strerror or exc})")
                continue
            if not has_records:
                continue

            if src_hint == "auto":
                chosen = detected
            else:
                chosen = src_hint if detected == src_hint else None
            if chosen is None:
                continue

            try:
                stream = iter_jsonl_stream(path)
                if chosen == "antigravity":
                    ps = parse_antigravity(stream, path, date_str, tz)
                elif chosen == "claude":
                    ps = parse_claude(stream, path, date_str, tz)
                elif chosen == "codex":
                    ps = parse_codex(stream, path, date_str, tz)
                elif chosen == "pobbot":
                    ps = parse_pobbot(stream, path, date_str, tz)
                else:
                    continue
            except OSError as exc:
                warnings.append(f"Skipped unreadable file: {redact_text(str(path), 180)} ({exc.strerror or exc})")
                continue

            all_parsed.append(ps)
            parsed_by_id[ps.session_id] = ps

    # Wire Claude subagent parent -> child edges
    for ps in all_parsed:
        if ps.source == "claude" and ps.is_subagent_file and ps.parent_hint:
            parent = parsed_by_id.get(ps.parent_hint)
            if parent is not None and parent.session_id != ps.session_id:
                parent.children.add(ps.session_id)

    has_estimated = any(ps.has_estimated_data for ps in all_parsed)

    # Check unresolved PobBot bridge references for target_date
    for ps in all_parsed:
        if ps.source == "pobbot" and ps.active_on_date_without_usage:
            unresolved = [aid for aid in sorted(ps.bridge_acp_ids) if aid not in parsed_by_id]
            if unresolved:
                has_estimated = True
                warnings.append(
                    f"PobBot session '{redact_text(ps.session_id, 64)}' has no inline usage and unresolved bridge ID(s): "
                    + ", ".join(u[:8] for u in unresolved)
                )

    # Identify spawned child IDs across all sessions
    all_spawned: set[str] = set()
    for ps in all_parsed:
        for cid in ps.children:
            if cid != ps.session_id:
                all_spawned.add(cid)

    # Choose roots: sessions not spawned as children of another known session.
    # For Antigravity cycle-safety, keep human-initiated sessions (with USER_INPUT) as roots
    # even if a descendant transcript contains a cycle back-edge pointing to them.
    root_ids: list[str] = []
    seen_roots: set[str] = set()
    for ps in sorted(all_parsed, key=lambda x: x.session_id):
        if ps.session_id in seen_roots:
            continue
        if ps.session_id in all_spawned:
            if not (ps.source == "antigravity" and ps.has_user_input):
                continue
        seen_roots.add(ps.session_id)
        root_ids.append(ps.session_id)

    # Defensive guard for pure cycle where every session was referenced as a child
    if not root_ids and parsed_by_id:
        first_id = min(parsed_by_id.keys())
        root_ids.append(first_id)

    root_id_set = set(root_ids)

    # Track missing linked subagent transcripts
    missing_children: set[str] = set()
    for ps in all_parsed:
        if ps.source == "antigravity":
            for cid in ps.children:
                if cid not in parsed_by_id:
                    missing_children.add(cid)
    if missing_children:
        has_estimated = True
        for mc in sorted(missing_children):
            warnings.append(f"Missing linked subagent transcript: {mc[:8]}")

    grand_main_raw = empty_bucket()
    grand_rollup_raw = empty_bucket()
    grand_counted_ids: set[str] = set()
    child_to_roots: dict[str, list[str]] = {}
    session_records: list[dict[str, Any]] = []

    for rid in root_ids:
        root_ps = parsed_by_id[rid]
        # BFS descendants with cycle guard and root_id_set exclusion
        visited: set[str] = {rid}
        queue: deque[str] = deque(
            cid for cid in sorted(root_ps.children) if cid not in visited and cid not in root_id_set
        )
        descendants: list[str] = []
        while queue:
            cur = queue.popleft()
            if cur in visited or cur in root_id_set:
                continue
            visited.add(cur)
            cur_ps = parsed_by_id.get(cur)
            if cur_ps is None:
                continue
            descendants.append(cur)
            for nxt in sorted(cur_ps.children):
                if nxt not in visited and nxt not in root_id_set:
                    queue.append(nxt)

        rollup_raw = empty_bucket()
        merge_bucket(rollup_raw, root_ps.bucket)
        rollup_models: dict[str, int] = dict(root_ps.models)
        active_descendants: list[str] = []

        for did in descendants:
            d_ps = parsed_by_id[did]
            if d_ps.bucket["turns"] > 0:
                active_descendants.append(did)
                merge_bucket(rollup_raw, d_ps.bucket)
                for m_name, m_toks in d_ps.models.items():
                    rollup_models[m_name] = rollup_models.get(m_name, 0) + m_toks

        if rollup_raw["turns"] == 0:
            continue

        merge_bucket(grand_main_raw, root_ps.bucket)
        if rid not in grand_counted_ids:
            grand_counted_ids.add(rid)
            merge_bucket(grand_rollup_raw, root_ps.bucket)
        for did in active_descendants:
            child_to_roots.setdefault(did, []).append(rid)
            if did not in grand_counted_ids:
                grand_counted_ids.add(did)
                merge_bucket(grand_rollup_raw, parsed_by_id[did].bucket)

        main_fin = finalize_bucket(root_ps.bucket)
        rollup_fin = finalize_bucket(rollup_raw)
        top_models_list = [
            {"model": m_name, "total_tokens": m_toks}
            for m_name, m_toks in sorted(rollup_models.items(), key=lambda kv: (-kv[1], kv[0]))[:top_models]
        ]
        low_cache_warning = (
            rollup_fin["total_tokens"] >= low_cache_min_tokens
            and rollup_fin["cache_hit_rate"] < low_cache_min_hit_rate
        )
        safe_id = redact_text(rid, 160) or "(unknown)"
        safe_short_id = safe_id[:8]
        session_records.append(
            {
                "id": safe_id,
                "short_id": safe_short_id,
                "source": root_ps.source,
                "title": root_ps.title,
                "subagent_count": len(active_descendants),
                "main": main_fin,
                "rollup": rollup_fin,
                "share_of_total_pct": 0.0,
                "share_of_active_billable_pct": 0.0,
                "top_models": top_models_list,
                "low_cache_warning": low_cache_warning,
            }
        )

    grand_main_fin = finalize_bucket(grand_main_raw)
    grand_rollup_fin = finalize_bucket(grand_rollup_raw)
    total_denom = grand_rollup_fin["total_tokens"]
    billable_denom = grand_rollup_fin["active_billable"]

    for s in session_records:
        r = s["rollup"]
        s["share_of_total_pct"] = round((r["total_tokens"] / total_denom) * 100.0, 2) if total_denom > 0 else 0.0
        s["share_of_active_billable_pct"] = (
            round((r["active_billable"] / billable_denom) * 100.0, 2) if billable_denom > 0 else 0.0
        )

    session_records.sort(key=lambda s: (-s["rollup"]["total_tokens"], s["id"]))
    cross_session_overlap = [
        {"child_id": cid, "root_ids": sorted(roots)}
        for cid, roots in sorted(child_to_roots.items())
        if len(roots) > 1
    ]

    measurement_mode = "estimated_only" if has_estimated else "exact"

    return {
        "date": date_str,
        "tz_offset": tz_offset_str,
        "source": source,
        "measurement_mode": measurement_mode,
        "session_count": len(session_records),
        "grand_totals": {
            "main_only": grand_main_fin,
            "rollup_with_subagents": grand_rollup_fin,
        },
        "cross_session_overlap": cross_session_overlap,
        "warnings": warnings,
        "sessions": session_records,
    }


# ---------------------------------------------------------------------------
# Rendering & CLI
# ---------------------------------------------------------------------------

def _escape_md_cell(value: str) -> str:
    clean = redact_text(value, 0)
    return clean.replace("|", "\\|").replace("`", "\\`").strip()


def render_markdown(report: dict[str, Any]) -> str:
    gm = report["grand_totals"]["main_only"]
    gr = report["grand_totals"]["rollup_with_subagents"]
    sessions = report["sessions"]
    overlap = report["cross_session_overlap"]
    warnings = report["warnings"]

    lines = [
        f"## Daily Token Report ({report['date']} {report['tz_offset']})",
        "",
        (
            f"- Source: `{report['source']}` · Mode: `{report['measurement_mode']}` "
            f"· Sessions: **{report['session_count']}**"
        ),
        (
            f"- Total tokens (deduped rollup): **{gr['total_tokens']:,}** "
            f"(main `{gm['total_tokens']:,}` + subagents `{gr['total_tokens'] - gm['total_tokens']:,}`) "
            f"· Active billable: **{gr['active_billable']:,}** "
            f"· Cache hit rate: **{gr['cache_hit_rate'] * 100:.2f}%**"
        ),
        "",
    ]

    if not sessions:
        lines.append("No active sessions with token usage found for this date.")
    else:
        lines.extend(
            [
                "| Session | ID | Source | Total (Rollup) | Total % | Active Billable | Billable % | Subagents | Cache Hit | Top Models | Flag |",
                "| --- | --- | --- | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |",
            ]
        )
        for s in sessions:
            r = s["rollup"]
            title = _escape_md_cell(s["title"])
            models_str = (
                ", ".join(f"`{_escape_md_cell(m['model'])}`" for m in s["top_models"])
                if s["top_models"]
                else "-"
            )
            flag = "LOW_CACHE" if s["low_cache_warning"] else "-"
            lines.append(
                f"| {title} | `{_escape_md_cell(s['short_id'])}` | `{s['source']}` | {r['total_tokens']:,} "
                f"| {s['share_of_total_pct']:.2f}% | {r['active_billable']:,} "
                f"| {s['share_of_active_billable_pct']:.2f}% | {s['subagent_count']} "
                f"| {r['cache_hit_rate'] * 100:.2f}% | {models_str} | {flag} |"
            )
        lines.append(
            f"| **Total (deduped)** | - | - | **{gr['total_tokens']:,}** | **100.00%** "
            f"| **{gr['active_billable']:,}** | **100.00%** | - "
            f"| **{gr['cache_hit_rate'] * 100:.2f}%** | - | - |"
        )

    if overlap:
        lines.append("")
        lines.append(
            f"> Cross-session overlap: {len(overlap)} shared subagent(s) deduplicated in grand totals."
        )
    if warnings:
        lines.append("")
        lines.append("> Warnings:")
        for w in warnings:
            lines.append(f"> - {_escape_md_cell(w)}")
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Cross-host daily token usage and subagent rollup reporter with --json output."
    )
    parser.add_argument(
        "--date",
        default=None,
        help="Target calendar date in YYYY-MM-DD (defaults to today in --tz-offset).",
    )
    parser.add_argument(
        "--source",
        choices=("auto", "antigravity", "claude", "codex", "pobbot"),
        default="auto",
        help="Host log source to scan (default: auto).",
    )
    parser.add_argument(
        "--root",
        default=None,
        help="Directory root to scan (validated fail-closed; defaults to standard host dirs).",
    )
    parser.add_argument(
        "--tz-offset",
        default=DEFAULT_TZ_OFFSET,
        help=f"Timezone offset in +/-HH:MM (default: {DEFAULT_TZ_OFFSET}).",
    )
    parser.add_argument(
        "--format",
        choices=("json", "markdown"),
        default="json",
        help="Output format (default: json).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout (alias for --format json).",
    )
    parser.add_argument(
        "--top-models",
        type=int,
        default=DEFAULT_TOP_MODELS,
        help=f"Number of top models per session (default: {DEFAULT_TOP_MODELS}).",
    )
    parser.add_argument(
        "--low-cache-min-tokens",
        type=int,
        default=DEFAULT_LOW_CACHE_MIN_TOKENS,
        help=f"Minimum rollup tokens to evaluate low-cache warning (default: {DEFAULT_LOW_CACHE_MIN_TOKENS}).",
    )
    parser.add_argument(
        "--low-cache-min-hit-rate",
        type=float,
        default=DEFAULT_LOW_CACHE_MIN_HIT_RATE,
        help=f"Cache hit rate threshold below which warning triggers (default: {DEFAULT_LOW_CACHE_MIN_HIT_RATE}).",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    want_json = bool(args.json) or args.format == "json"

    try:
        tz_offset_str, tz = parse_tz_offset(args.tz_offset)
        date_str = validate_date(args.date, tz)
        if args.top_models < 0:
            raise ReportInputError("--top-models must be >= 0.")
        if args.low_cache_min_tokens < 0:
            raise ReportInputError("--low-cache-min-tokens must be >= 0.")
        if not (0.0 <= args.low_cache_min_hit_rate <= 1.0):
            raise ReportInputError("--low-cache-min-hit-rate must be in [0.0, 1.0].")

        report = generate_report(
            date_str=date_str,
            tz_offset_str=tz_offset_str,
            tz=tz,
            source=args.source,
            root_arg=args.root,
            top_models=args.top_models,
            low_cache_min_tokens=args.low_cache_min_tokens,
            low_cache_min_hit_rate=args.low_cache_min_hit_rate,
        )
    except ReportInputError as exc:
        msg = redact_text(str(exc), 300)
        if want_json:
            print(json.dumps({"ok": False, "error": msg}, ensure_ascii=False))
        else:
            print(f"ERROR: {msg}", file=sys.stderr)
        return 1

    if want_json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    else:
        print(render_markdown(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
