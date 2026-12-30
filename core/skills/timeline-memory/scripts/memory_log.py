#!/usr/bin/env python3
"""Deterministic, zero-dependency CLI for pure-Markdown timeline memory logs."""

from __future__ import annotations

import argparse
import datetime as _dt
import errno
import json
import os
import re
import stat
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1

DEFAULT_MAX_RECENT = 12
DEFAULT_MAX_BYTES = 4096
DEFAULT_KEEP_ENTRIES = 30
DEFAULT_MAX_PINNED = 8
DEFAULT_SCAN_MAX_BYTES = 24576
MAX_JSONL_LINE_BYTES = 65536
MAX_MEMORY_FILE_BYTES = 512 * 1024
ARCHIVE_DIR_NAME = "memory-archive"

_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DATE_HEADING_RE = re.compile(r"^###\s+(\d{4}-\d{2}-\d{2})\s*$")
_SECTION_HEADING_RE = re.compile(r"^##\s+(.+?)\s*$")
_BULLET_RE = re.compile(r"^\s*[-*]\s+(.*)$")
_ALLOWED_SCAN_TYPES = frozenset({"user", "assistant", "error"})

# Secret detection rules (ordered deterministic checks; never echo matched values).
_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "pem_private_key",
        re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"),
    ),
    (
        "api_sk_prefix",
        re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-|svcacct-)?[A-Za-z0-9_-]{10,}"),
    ),
    (
        "github_token",
        re.compile(r"(?<![A-Za-z0-9_-])gh[pousr]_[A-Za-z0-9]{10,}"),
    ),
    (
        "github_pat",
        re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{10,}"),
    ),
    (
        "aws_access_key",
        re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{12,}"),
    ),
    (
        "slack_token",
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"),
    ),
    (
        "google_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])AIza[0-9A-Za-z_-]{20,}"),
    ),
    (
        "jwt_token",
        re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    ),
    (
        "cloudflare_token",
        re.compile(r"(?<![A-Za-z0-9_-])cfut_[A-Za-z0-9_-]{20,}"),
    ),
    (
        "resend_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])re_[A-Za-z0-9_-]{20,}"),
    ),
    (
        "bearer_header",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    ),
    (
        "basic_header",
        re.compile(r"(?i)\bBasic\s+[A-Za-z0-9+/=]{12,}"),
    ),
    (
        "credential_kv",
        re.compile(
            r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|passwd)"
            r"\s*[:=]\s*[\"']?[A-Za-z0-9._~+/=-]{8,}"
        ),
    ),
    (
        "generic_token_eq",
        re.compile(r"(?i)\b(?:token|secret)\s*=\s*[\"']?[A-Za-z0-9._~+/=-]{8,}"),
    ),
)

_UNIX_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+(?=/|$|[\s\"')\].,;:!?`])"
)
_WIN_HOME_RE = re.compile(
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+"
)
_PROMPT_TAG_RE = re.compile(r"<(/?)(active_subagent_role|atom_memory)\b", re.IGNORECASE)
_ANSI_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_ANSI_CSI_RE = re.compile(r"\x1b\[[0-?]*[ -/]*[@-~]")
_ANSI_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_CONTROL_BIDI_RE = re.compile(r"[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")


class MemoryErrorFail(Exception):
    """Fail-closed CLI error carrying a machine-readable error code."""

    def __init__(self, code: str, message: str, extra: dict[str, Any] | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.extra = extra or {}


@dataclass
class MemoryDoc:
    """Structured representation of a pure-Markdown memory.md document."""

    preamble_lines: list[str] = field(default_factory=list)
    pinned: list[str] = field(default_factory=list)
    timeline: dict[str, list[str]] = field(default_factory=dict)
    other_sections: list[tuple[str, list[str]]] = field(default_factory=list)
    has_pinned_heading: bool = False
    has_timeline_heading: bool = False


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
    else:
        if not payload.get("ok", False):
            sys.stdout.write(f"ERROR [{payload.get('error_code', 'E_FAIL')}]: {payload.get('error', '')}\n")
        elif "rendered_window" in payload:
            rw = payload.get("rendered_window")
            sys.stdout.write((rw + "\n") if rw else "(empty)\n")
        else:
            sys.stdout.write(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")


def _validate_date(value: str) -> str:
    if not isinstance(value, str) or not _DATE_RE.match(value):
        raise MemoryErrorFail("E_INVALID_DATE", f"Date must match YYYY-MM-DD, got '{value}'.")
    try:
        _dt.date.fromisoformat(value)
    except ValueError as exc:
        raise MemoryErrorFail("E_INVALID_DATE", f"Invalid calendar date '{value}': {exc}") from exc
    return value


def _validate_raw_path(raw: str, label: str = "path") -> Path:
    if not isinstance(raw, str) or not raw.strip() or "\x00" in raw:
        raise MemoryErrorFail("E_INVALID_PATH", f"Invalid {label}.")
    norm = raw.replace("\\", "/")
    parts = norm.split("/")
    if any(p == ".." for p in parts):
        raise MemoryErrorFail("E_PATH_TRAVERSAL", f"Path traversal ('..') rejected in {label}.")
    return Path(raw).expanduser()


def _is_symlink_lstat(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        raise MemoryErrorFail("E_IO", f"Unable to inspect path '{path}': {exc}") from exc
    return stat.S_ISLNK(st.st_mode)


def _reject_symlink(path: Path, label: str = "path") -> None:
    if _is_symlink_lstat(path):
        raise MemoryErrorFail("E_SYMLINK_REJECTED", f"Symlink rejected at {label}: '{path.name}'.")


def _validate_file_target(raw: str, label: str = "memory_md") -> Path:
    path = _validate_raw_path(raw, label)
    _reject_symlink(path, label)
    _reject_symlink(path.parent, f"{label} parent")
    if path.exists() and path.is_dir():
        raise MemoryErrorFail("E_INVALID_PATH", f"Expected a file for {label}, found a directory.")
    return path


def _validate_dir_target(raw: str, label: str = "sessions_dir") -> Path:
    path = _validate_raw_path(raw, label)
    _reject_symlink(path, label)
    if not path.exists():
        raise MemoryErrorFail("E_NOT_FOUND", f"Directory not found: '{raw}'.")
    if not path.is_dir():
        raise MemoryErrorFail("E_INVALID_PATH", f"Expected a directory for {label}.")
    return path


def _normalize_item(text: str) -> str:
    cleaned = _ANSI_OSC_RE.sub("", text)
    cleaned = _ANSI_CSI_RE.sub("", cleaned)
    cleaned = _ANSI_ESC_RE.sub("", cleaned)
    cleaned = re.sub(r"[\r\n\t]+", " ", cleaned)
    cleaned = _CONTROL_BIDI_RE.sub("", cleaned)
    collapsed = cleaned.strip()
    collapsed = re.sub(r"^[-*]\s+", "", collapsed)
    collapsed = re.sub(r"\s+", " ", collapsed).strip()
    return collapsed


def _dedup_key(text: str) -> str:
    return re.sub(r"\s+", " ", text.strip()).casefold()


def _detect_secret_rules(text: str) -> list[str]:
    hits: list[str] = []
    for name, pattern in _SECRET_PATTERNS:
        if pattern.search(text):
            hits.append(name)
    return hits


def _redact_secrets(text: str) -> tuple[str, int]:
    redacted = text
    count = 0
    for _name, pattern in _SECRET_PATTERNS:
        redacted, n = pattern.subn("[REDACTED]", redacted)
        count += n
    return redacted, count


def _redact_home_paths(text: str) -> tuple[str, int]:
    redacted, n1 = _UNIX_HOME_RE.subn("~", text)
    redacted, n2 = _WIN_HOME_RE.subn("~", redacted)
    return redacted, n1 + n2


def _escape_prompt_tags(text: str) -> str:
    return _PROMPT_TAG_RE.sub(lambda m: f"&lt;{m.group(1)}{m.group(2)}", text)


def _utf8_len(text: str) -> int:
    return len(text.encode("utf-8"))


def _truncate_utf8(text: str, max_bytes: int, ellipsis: str = "...") -> str:
    if max_bytes <= 0:
        return ""
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text
    ell_bytes = ellipsis.encode("utf-8")
    if max_bytes <= len(ell_bytes):
        return raw[:max_bytes].decode("utf-8", errors="ignore")
    budget = max_bytes - len(ell_bytes)
    return raw[:budget].decode("utf-8", errors="ignore") + ellipsis


def _atomic_write_text(path: Path, text: str) -> None:
    _reject_symlink(path, path.name)
    parent = path.parent
    _reject_symlink(parent, f"{path.name} parent")
    parent.mkdir(parents=True, exist_ok=True)
    _reject_symlink(parent, f"{path.name} parent")
    data = text.encode("utf-8")
    fd, tmp_name = tempfile.mkstemp(dir=str(parent), prefix=".tmp-timeline-memory-")
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception as exc:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise MemoryErrorFail("E_IO", f"Atomic write failed for '{path.name}': {exc}") from exc


def _open_regular_nofollow(path: Path, label: str) -> tuple[int, os.stat_result]:
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(str(path), flags)
    except OSError as exc:
        if exc.errno == errno.ELOOP:
            raise MemoryErrorFail("E_SYMLINK_REJECTED", f"Symlink rejected at {label}: '{path.name}'.") from exc
        raise MemoryErrorFail("E_IO", f"Unable to open '{path.name}': {exc}") from exc
    try:
        st = os.fstat(fd)
    except OSError as exc:
        os.close(fd)
        raise MemoryErrorFail("E_IO", f"Unable to stat '{path.name}': {exc}") from exc
    if not stat.S_ISREG(st.st_mode):
        os.close(fd)
        raise MemoryErrorFail("E_INVALID_PATH", f"Non-regular file rejected at {label}: '{path.name}'.")
    return fd, st


def _read_text_file(path: Path) -> str:
    _reject_symlink(path, path.name)
    fd, st = _open_regular_nofollow(path, path.name)
    if st.st_size > MAX_MEMORY_FILE_BYTES:
        os.close(fd)
        raise MemoryErrorFail(
            "E_FILE_TOO_LARGE",
            f"File '{path.name}' exceeds {MAX_MEMORY_FILE_BYTES} bytes limit.",
        )
    try:
        with os.fdopen(fd, "rb") as fh:
            raw = fh.read(MAX_MEMORY_FILE_BYTES + 1)
    except OSError as exc:
        raise MemoryErrorFail("E_IO", f"Unable to read '{path.name}': {exc}") from exc
    if len(raw) > MAX_MEMORY_FILE_BYTES:
        raise MemoryErrorFail(
            "E_FILE_TOO_LARGE",
            f"File '{path.name}' exceeds {MAX_MEMORY_FILE_BYTES} bytes limit.",
        )
    if b"\x00" in raw[:8192]:
        raise MemoryErrorFail("E_INVALID_INPUT", f"Binary data rejected in '{path.name}'.")
    return raw.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")


def _parse_memory_md(text: str) -> MemoryDoc:
    doc = MemoryDoc()
    lines = text.split("\n")
    if lines and lines[-1] == "":
        lines = lines[:-1]

    section: str | None = None
    current_date: str | None = None
    other_heading: str | None = None
    other_buf: list[str] = []

    def _flush_other() -> None:
        nonlocal other_heading, other_buf
        if other_heading is not None:
            while other_buf and other_buf[-1] == "":
                other_buf.pop()
            doc.other_sections.append((other_heading, list(other_buf)))
            other_heading = None
            other_buf = []

    for line in lines:
        m_sec = _SECTION_HEADING_RE.match(line)
        if m_sec:
            _flush_other()
            title = m_sec.group(1).strip()
            low = title.lower()
            current_date = None
            if low == "pinned":
                section = "pinned"
                doc.has_pinned_heading = True
            elif low == "timeline":
                section = "timeline"
                doc.has_timeline_heading = True
            else:
                section = "other"
                other_heading = title
                other_buf = []
            continue

        if section is None:
            doc.preamble_lines.append(line)
        elif section == "pinned":
            m_b = _BULLET_RE.match(line)
            if m_b:
                item = _normalize_item(m_b.group(1))
                if item:
                    doc.pinned.append(item)
            elif line.strip():
                doc.pinned.append(_normalize_item(line))
        elif section == "timeline":
            m_d = _DATE_HEADING_RE.match(line.strip())
            if m_d:
                current_date = m_d.group(1)
                doc.timeline.setdefault(current_date, [])
                continue
            m_b = _BULLET_RE.match(line)
            if m_b and current_date is not None:
                item = _normalize_item(m_b.group(1))
                if item:
                    doc.timeline[current_date].append(item)
            elif line.strip() and current_date is not None:
                doc.timeline[current_date].append(_normalize_item(line))
            elif line.strip():
                # Un-dated line inside ## Timeline: preserve cleanly in preamble.
                doc.preamble_lines.append(line)
        elif section == "other":
            other_buf.append(line)

    _flush_other()
    while doc.preamble_lines and doc.preamble_lines[-1] == "":
        doc.preamble_lines.pop()
    return doc


def _has_legacy_preamble(doc: MemoryDoc) -> list[str]:
    out: list[str] = []
    for line in doc.preamble_lines:
        s = line.strip()
        if not s:
            if out:
                out.append("")
            continue
        if s.lower() == "# memory":
            continue
        out.append(line.rstrip())
    while out and out[-1] == "":
        out.pop()
    return out


def _render_memory_md(doc: MemoryDoc) -> str:
    parts: list[str] = ["# Memory"]
    legacy = _has_legacy_preamble(doc)
    if legacy:
        parts.append("")
        parts.extend(legacy)

    parts.append("")
    parts.append("## Pinned")
    for item in doc.pinned:
        parts.append(f"- {item}")

    parts.append("")
    parts.append("## Timeline")
    for date_str in sorted(doc.timeline.keys(), reverse=True):
        entries = doc.timeline[date_str]
        if not entries:
            continue
        parts.append("")
        parts.append(f"### {date_str}")
        for entry in entries:
            parts.append(f"- {entry}")

    for heading, body_lines in doc.other_sections:
        parts.append("")
        parts.append(f"## {heading}")
        if body_lines:
            parts.extend(body_lines)

    return "\n".join(parts) + "\n"


def _render_archive_md(month: str, entries_by_date: dict[str, list[str]]) -> str:
    parts: list[str] = [f"# Memory Archive {month}"]
    for date_str in sorted(entries_by_date.keys(), reverse=True):
        entries = entries_by_date[date_str]
        if not entries:
            continue
        parts.append("")
        parts.append(f"### {date_str}")
        for entry in entries:
            parts.append(f"- {entry}")
    return "\n".join(parts) + "\n"


def _parse_archive_md(text: str) -> dict[str, list[str]]:
    by_date: dict[str, list[str]] = {}
    current_date: str | None = None
    for line in text.split("\n"):
        m_d = _DATE_HEADING_RE.match(line.strip())
        if m_d:
            current_date = m_d.group(1)
            by_date.setdefault(current_date, [])
            continue
        if current_date is None:
            continue
        m_b = _BULLET_RE.match(line)
        if m_b:
            item = _normalize_item(m_b.group(1))
            if item:
                by_date[current_date].append(item)
        elif line.strip():
            by_date[current_date].append(_normalize_item(line))
    return by_date


def _count_timeline_entries(timeline: dict[str, list[str]]) -> int:
    return sum(len(items) for items in timeline.values())


def _split_for_rollover(
    timeline: dict[str, list[str]], keep_entries: int
) -> tuple[dict[str, list[str]], dict[str, list[str]], int]:
    """Keep the newest keep_entries entries in timeline; return (kept, overflow_by_month, overflow_count)."""
    flat_newest_first: list[tuple[str, str]] = []
    for date_str in sorted(timeline.keys(), reverse=True):
        for item in timeline[date_str]:
            flat_newest_first.append((date_str, item))

    if len(flat_newest_first) <= keep_entries:
        return {k: list(v) for k, v in timeline.items() if v}, {}, 0

    kept_pairs = flat_newest_first[:keep_entries]
    overflow_pairs = flat_newest_first[keep_entries:]

    kept: dict[str, list[str]] = {}
    for date_str, item in kept_pairs:
        kept.setdefault(date_str, []).append(item)

    overflow_by_date: dict[str, list[str]] = {}
    for date_str, item in overflow_pairs:
        overflow_by_date.setdefault(date_str, []).append(item)

    return kept, overflow_by_date, len(overflow_pairs)


def _write_archives_first(memory_path: Path, overflow_by_date: dict[str, list[str]]) -> list[str]:
    """Merge overflow entries idempotently into memory-archive/YYYY-MM.md via atomic writes."""
    if not overflow_by_date:
        return []
    archive_dir = memory_path.parent / ARCHIVE_DIR_NAME
    _reject_symlink(archive_dir, ARCHIVE_DIR_NAME)
    if archive_dir.exists() and not archive_dir.is_dir():
        raise MemoryErrorFail("E_INVALID_PATH", f"'{ARCHIVE_DIR_NAME}' exists and is not a directory.")
    archive_dir.mkdir(parents=True, exist_ok=True)
    _reject_symlink(archive_dir, ARCHIVE_DIR_NAME)

    by_month: dict[str, dict[str, list[str]]] = {}
    for date_str, items in overflow_by_date.items():
        month = date_str[:7]
        by_month.setdefault(month, {}).setdefault(date_str, []).extend(items)

    written_files: list[str] = []
    for month in sorted(by_month.keys()):
        target = archive_dir / f"{month}.md"
        _reject_symlink(target, f"{ARCHIVE_DIR_NAME}/{month}.md")
        existing: dict[str, list[str]] = {}
        if target.exists():
            if target.is_dir():
                raise MemoryErrorFail("E_INVALID_PATH", f"Archive target '{target.name}' is a directory.")
            existing = _parse_archive_md(_read_text_file(target))

        for date_str, new_items in by_month[month].items():
            cur_list = existing.setdefault(date_str, [])
            seen = {_dedup_key(x) for x in cur_list}
            for item in new_items:
                dk = _dedup_key(item)
                if dk not in seen:
                    cur_list.append(item)
                    seen.add(dk)

        _atomic_write_text(target, _render_archive_md(month, existing))
        written_files.append(str(target))
    return written_files


def _build_rendered_window(
    pinned: list[str],
    timeline_entries: list[dict[str, str]],
    legacy_lines: list[str],
    max_bytes: int,
) -> tuple[str | None, bool]:
    if not pinned and not timeline_entries and not legacy_lines:
        return None, False

    out_lines: list[str] = []
    used_bytes = 0
    truncated = False

    def _try_append(raw_line: str) -> bool:
        nonlocal used_bytes, truncated
        escaped = _escape_prompt_tags(raw_line)
        prefix = "\n" if out_lines else ""
        candidate = prefix + escaped
        c_bytes = _utf8_len(candidate)
        if used_bytes + c_bytes <= max_bytes:
            out_lines.append(escaped)
            used_bytes += c_bytes
            return True
        truncated = True
        return False

    def _try_append_clipped(raw_line: str) -> bool:
        nonlocal used_bytes, truncated
        if _try_append(raw_line):
            return True
        escaped = _escape_prompt_tags(raw_line)
        prefix = "\n" if out_lines else ""
        remaining = max_bytes - used_bytes - _utf8_len(prefix)
        if remaining >= 6:
            clipped = _truncate_utf8(escaped, remaining)
            if clipped:
                out_lines.append(clipped)
                used_bytes += _utf8_len(prefix + clipped)
        truncated = True
        return False

    if pinned:
        if _try_append("## Pinned"):
            for item in pinned:
                if not _try_append_clipped(f"- {item}"):
                    break
        else:
            truncated = True

    if timeline_entries and not truncated:
        header = "## Timeline"
        if out_lines:
            if not _try_append(""):
                return "\n".join(out_lines), True
        if _try_append(header):
            last_date: str | None = None
            for entry in timeline_entries:
                d = entry["date"]
                if d != last_date:
                    if not _try_append(f"### {d}"):
                        break
                    last_date = d
                if not _try_append_clipped(f"- {entry['text']}"):
                    break

    if not pinned and not timeline_entries and legacy_lines:
        for line in legacy_lines:
            if not _try_append_clipped(line):
                break

    if not out_lines:
        fallback = _escape_prompt_tags(
            f"- {pinned[0]}" if pinned else (f"- {timeline_entries[0]['text']}" if timeline_entries else legacy_lines[0])
        )
        return _truncate_utf8(fallback, max_bytes), True

    rendered = "\n".join(out_lines)
    if _utf8_len(rendered) > max_bytes:
        rendered = _truncate_utf8(rendered, max_bytes)
        truncated = True
    return rendered, truncated


# ---------------------------------------------------------------------------
# Subcommand handlers
# ---------------------------------------------------------------------------

def cmd_init(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.max_recent < 1:
        raise MemoryErrorFail("E_INVALID_INPUT", "--max-recent must be >= 1.")
    path = _validate_file_target(args.memory_md, "memory_md")
    if path.exists():
        return EXIT_OK, {
            "ok": True,
            "status": "exists",
            "created": False,
            "path": str(path),
            "max_recent": args.max_recent,
        }
    _atomic_write_text(path, _render_memory_md(MemoryDoc()))
    return EXIT_OK, {
        "ok": True,
        "status": "created",
        "created": True,
        "path": str(path),
        "max_recent": args.max_recent,
    }


def cmd_read(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.max_entries < 0:
        raise MemoryErrorFail("E_INVALID_INPUT", "--max-entries must be >= 0.")
    if args.max_bytes < 1:
        raise MemoryErrorFail("E_INVALID_INPUT", "--max-bytes must be >= 1.")
    path = _validate_file_target(args.memory_md, "memory_md")
    if not path.exists():
        return EXIT_OK, {
            "ok": True,
            "status": "empty",
            "exists": False,
            "path": str(path),
            "pinned": [],
            "timeline": [],
            "total_pinned": 0,
            "total_entries": 0,
            "rendered_window": None,
            "rendered_bytes": 0,
            "truncated": False,
        }

    doc = _parse_memory_md(_read_text_file(path))
    flat_timeline: list[dict[str, str]] = []
    for date_str in sorted(doc.timeline.keys(), reverse=True):
        for item in doc.timeline[date_str]:
            flat_timeline.append({"date": date_str, "text": item})

    sliced = flat_timeline[: args.max_entries] if args.max_entries > 0 else []
    legacy_lines = _has_legacy_preamble(doc)
    rendered, truncated = _build_rendered_window(doc.pinned, sliced, legacy_lines, args.max_bytes)
    rendered_bytes = _utf8_len(rendered) if rendered is not None else 0
    status = "empty" if rendered is None else "ok"

    return EXIT_OK, {
        "ok": True,
        "status": status,
        "exists": True,
        "path": str(path),
        "pinned": list(doc.pinned),
        "timeline": sliced,
        "total_pinned": len(doc.pinned),
        "total_entries": len(flat_timeline),
        "rendered_window": rendered,
        "rendered_bytes": rendered_bytes,
        "truncated": truncated,
    }


def _collect_items(raw_items: list[str] | None, items_json: str | None) -> list[str]:
    collected: list[str] = []
    if raw_items:
        collected.extend(raw_items)
    if items_json is not None:
        try:
            parsed = json.loads(items_json)
        except json.JSONDecodeError as exc:
            raise MemoryErrorFail("E_INVALID_JSON", f"--items-json is not valid JSON: {exc}") from exc
        if not isinstance(parsed, list):
            raise MemoryErrorFail("E_INVALID_JSON", "--items-json must be a JSON array of strings.")
        for elem in parsed:
            if not isinstance(elem, str):
                raise MemoryErrorFail("E_INVALID_JSON", "Every element in --items-json must be a string.")
            collected.append(elem)

    normalized: list[str] = []
    for raw in collected:
        item = _normalize_item(raw)
        if item:
            normalized.append(item)
    return normalized


def cmd_append(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    date_str = _validate_date(args.date)
    if args.keep_entries < 1:
        raise MemoryErrorFail("E_INVALID_INPUT", "--keep-entries must be >= 1.")
    path = _validate_file_target(args.memory_md, "memory_md")
    items = _collect_items(args.item, args.items_json)

    # Strict NO_OP gate on empty list: zero writes.
    if not items:
        return EXIT_OK, {
            "ok": True,
            "status": "noop",
            "reason": "no_items",
            "written": False,
            "path": str(path),
            "date": date_str,
            "added_count": 0,
            "skipped_duplicates": 0,
            "redacted_home_paths": 0,
            "rolled_over_count": 0,
            "archive_files": [],
        }

    # Fail-closed secret gate BEFORE any filesystem mutation.
    matched_rules: set[str] = set()
    for item in items:
        matched_rules.update(_detect_secret_rules(item))
    if matched_rules:
        raise MemoryErrorFail(
            "E_SECRET_DETECTED",
            "Secret pattern detected in input item; write aborted without modifying memory.md.",
            {"matched_rules": sorted(matched_rules)},
        )

    # Redact home paths.
    redacted_items: list[str] = []
    total_redactions = 0
    for item in items:
        cleaned, count = _redact_home_paths(item)
        total_redactions += count
        redacted_items.append(cleaned)

    doc = _parse_memory_md(_read_text_file(path)) if path.exists() else MemoryDoc()
    existing_for_date = doc.timeline.get(date_str, [])
    seen = {_dedup_key(x) for x in existing_for_date}

    new_items: list[str] = []
    skipped_dups = 0
    for item in redacted_items:
        dk = _dedup_key(item)
        if dk in seen:
            skipped_dups += 1
        else:
            seen.add(dk)
            new_items.append(item)

    # Strict NO_OP gate when all items are duplicates: zero writes.
    if not new_items:
        return EXIT_OK, {
            "ok": True,
            "status": "noop",
            "reason": "all_duplicates",
            "written": False,
            "path": str(path),
            "date": date_str,
            "added_count": 0,
            "skipped_duplicates": skipped_dups,
            "redacted_home_paths": total_redactions,
            "rolled_over_count": 0,
            "archive_files": [],
        }

    doc.timeline.setdefault(date_str, []).extend(new_items)
    kept_timeline, overflow_by_date, overflow_count = _split_for_rollover(doc.timeline, args.keep_entries)
    doc.timeline = kept_timeline

    planned_archives = [
        str(path.parent / ARCHIVE_DIR_NAME / f"{m}.md")
        for m in sorted({d[:7] for d in overflow_by_date.keys()})
    ]

    if args.dry_run:
        return EXIT_OK, {
            "ok": True,
            "status": "dry_run",
            "written": False,
            "path": str(path),
            "date": date_str,
            "added_count": len(new_items),
            "added_items": new_items,
            "skipped_duplicates": skipped_dups,
            "redacted_home_paths": total_redactions,
            "rolled_over_count": overflow_count,
            "archive_files": planned_archives,
            "total_entries": _count_timeline_entries(doc.timeline),
        }

    # Crash-safe ordering: archive FIRST, then memory.md SECOND.
    archive_files = _write_archives_first(path, overflow_by_date)
    _atomic_write_text(path, _render_memory_md(doc))

    return EXIT_OK, {
        "ok": True,
        "status": "appended",
        "written": True,
        "path": str(path),
        "date": date_str,
        "added_count": len(new_items),
        "added_items": new_items,
        "skipped_duplicates": skipped_dups,
        "redacted_home_paths": total_redactions,
        "rolled_over_count": overflow_count,
        "archive_files": archive_files,
        "total_entries": _count_timeline_entries(doc.timeline),
    }


def cmd_pin(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.max_pinned < 1:
        raise MemoryErrorFail("E_INVALID_INPUT", "--max-pinned must be >= 1.")
    has_item = args.item is not None
    has_unpin = args.unpin_index is not None
    if has_item == has_unpin:
        raise MemoryErrorFail("E_INVALID_INPUT", "Specify exactly one of --item or --unpin-index.")

    path = _validate_file_target(args.memory_md, "memory_md")
    if has_unpin:
        idx = args.unpin_index
        if not path.exists():
            raise MemoryErrorFail("E_INVALID_INDEX", "Cannot unpin: memory.md does not exist.")
        doc = _parse_memory_md(_read_text_file(path))
        if idx < 1 or idx > len(doc.pinned):
            raise MemoryErrorFail(
                "E_INVALID_INDEX",
                f"--unpin-index {idx} out of range (1..{len(doc.pinned)}).",
            )
        removed = doc.pinned.pop(idx - 1)
        _atomic_write_text(path, _render_memory_md(doc))
        return EXIT_OK, {
            "ok": True,
            "status": "unpinned",
            "written": True,
            "path": str(path),
            "removed": removed,
            "pinned_count": len(doc.pinned),
            "max_pinned": args.max_pinned,
            "pinned": list(doc.pinned),
        }

    item = _normalize_item(args.item)
    if not item:
        raise MemoryErrorFail("E_INVALID_INPUT", "--item must not be empty.")
    secret_hits = _detect_secret_rules(item)
    if secret_hits:
        raise MemoryErrorFail(
            "E_SECRET_DETECTED",
            "Secret pattern detected in pinned item; write aborted.",
            {"matched_rules": sorted(secret_hits)},
        )
    item, redactions = _redact_home_paths(item)

    doc = _parse_memory_md(_read_text_file(path)) if path.exists() else MemoryDoc()
    if any(_dedup_key(existing) == _dedup_key(item) for existing in doc.pinned):
        return EXIT_OK, {
            "ok": True,
            "status": "noop",
            "reason": "already_pinned",
            "written": False,
            "path": str(path),
            "item": item,
            "redacted_home_paths": redactions,
            "pinned_count": len(doc.pinned),
            "max_pinned": args.max_pinned,
            "pinned": list(doc.pinned),
        }

    if len(doc.pinned) >= args.max_pinned:
        raise MemoryErrorFail(
            "E_PINNED_LIMIT",
            f"Pinned limit reached ({len(doc.pinned)}/{args.max_pinned}). Unpin an entry first.",
            {"pinned_count": len(doc.pinned), "max_pinned": args.max_pinned},
        )

    doc.pinned.append(item)
    _atomic_write_text(path, _render_memory_md(doc))
    return EXIT_OK, {
        "ok": True,
        "status": "pinned",
        "written": True,
        "path": str(path),
        "item": item,
        "redacted_home_paths": redactions,
        "pinned_count": len(doc.pinned),
        "max_pinned": args.max_pinned,
        "pinned": list(doc.pinned),
    }


def cmd_rollover(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    if args.keep_entries < 1:
        raise MemoryErrorFail("E_INVALID_INPUT", "--keep-entries must be >= 1.")
    path = _validate_file_target(args.memory_md, "memory_md")
    if not path.exists():
        return EXIT_OK, {
            "ok": True,
            "status": "noop",
            "reason": "missing_file",
            "written": False,
            "path": str(path),
            "kept_entries": 0,
            "rolled_over_count": 0,
            "archive_files": [],
        }

    doc = _parse_memory_md(_read_text_file(path))
    total = _count_timeline_entries(doc.timeline)
    kept, overflow_by_date, overflow_count = _split_for_rollover(doc.timeline, args.keep_entries)
    if overflow_count == 0:
        return EXIT_OK, {
            "ok": True,
            "status": "noop",
            "reason": "within_limit",
            "written": False,
            "path": str(path),
            "kept_entries": total,
            "rolled_over_count": 0,
            "archive_files": [],
        }

    planned_archives = [
        str(path.parent / ARCHIVE_DIR_NAME / f"{m}.md")
        for m in sorted({d[:7] for d in overflow_by_date.keys()})
    ]
    if args.dry_run:
        return EXIT_OK, {
            "ok": True,
            "status": "dry_run",
            "written": False,
            "path": str(path),
            "kept_entries": _count_timeline_entries(kept),
            "rolled_over_count": overflow_count,
            "archive_files": planned_archives,
        }

    doc.timeline = kept
    archive_files = _write_archives_first(path, overflow_by_date)
    _atomic_write_text(path, _render_memory_md(doc))
    return EXIT_OK, {
        "ok": True,
        "status": "rolled_over",
        "written": True,
        "path": str(path),
        "kept_entries": _count_timeline_entries(kept),
        "rolled_over_count": overflow_count,
        "archive_files": archive_files,
    }


def _extract_record_text(rec: dict[str, Any]) -> str:
    for key in ("text", "error", "message", "content"):
        val = rec.get(key)
        if val is None:
            continue
        if isinstance(val, str):
            return val
        if isinstance(val, dict):
            inner = val.get("text") or val.get("message") or val.get("content")
            if isinstance(inner, str):
                return inner
        if isinstance(val, list):
            parts: list[str] = []
            for block in val:
                if isinstance(block, str):
                    parts.append(block)
                elif isinstance(block, dict):
                    bt = block.get("text") or block.get("content")
                    if isinstance(bt, str):
                        parts.append(bt)
            if parts:
                return " ".join(parts)
    return ""


def _ts_ms_to_local_date(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        dt = _dt.datetime.fromtimestamp(float(value) / 1000.0, tz=_dt.timezone.utc).astimezone()
    except (OSError, OverflowError, ValueError):
        return None
    return dt.date().isoformat()


def _iter_bounded_lines(path: Path, max_bytes: int) -> Any:
    """Stream lines in O(1) memory, returning (line_no, raw_bytes_or_none_if_oversized)."""
    fd, _st = _open_regular_nofollow(path, path.name)
    with os.fdopen(fd, "rb") as fh:
        line_no = 0
        while True:
            chunk = fh.readline(max_bytes + 1)
            if not chunk:
                break
            line_no += 1
            if len(chunk) > max_bytes and not chunk.endswith(b"\n"):
                # Drain remainder of oversized line without buffering it.
                while True:
                    tail = fh.readline(max_bytes)
                    if not tail or tail.endswith(b"\n"):
                        break
                yield line_no, None
                continue
            if len(chunk) > max_bytes:
                yield line_no, None
                continue
            yield line_no, chunk


def cmd_scan_jsonl(args: argparse.Namespace) -> tuple[int, dict[str, Any]]:
    target_date = _validate_date(args.date)
    if args.max_bytes < 1:
        raise MemoryErrorFail("E_INVALID_INPUT", "--max-bytes must be >= 1.")
    sessions_dir = _validate_dir_target(args.sessions_dir, "sessions_dir")
    slug_filter = args.slug.strip() if args.slug else None

    files_scanned = 0
    skipped_symlinks = 0
    malformed_lines = 0
    oversized_lines = 0
    turns = 0
    type_counts: dict[str, int] = {}
    events: list[dict[str, Any]] = []
    events_bytes = 2  # "[]"
    truncated = False

    for dirpath, dirnames, filenames in os.walk(sessions_dir, followlinks=False):
        cur = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname.startswith("."):
                continue
            dpath = cur / dname
            if _is_symlink_lstat(dpath):
                skipped_symlinks += 1
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname.startswith(".") or not fname.endswith(".jsonl"):
                continue
            fpath = cur / fname
            if _is_symlink_lstat(fpath):
                skipped_symlinks += 1
                continue
            if not fpath.is_file():
                continue

            files_scanned += 1
            rel_path = fpath.relative_to(sessions_dir).as_posix()
            try:
                line_iter = _iter_bounded_lines(fpath, MAX_JSONL_LINE_BYTES)
                for line_no, raw_line in line_iter:
                    if raw_line is None:
                        oversized_lines += 1
                        continue
                    stripped = raw_line.strip()
                    if not stripped:
                        continue
                    try:
                        rec = json.loads(stripped.decode("utf-8", errors="replace"))
                    except json.JSONDecodeError:
                        malformed_lines += 1
                        continue
                    if not isinstance(rec, dict):
                        malformed_lines += 1
                        continue

                    raw_type = rec.get("type")
                    if not isinstance(raw_type, str):
                        continue
                    rec_type = raw_type.strip().lower()
                    if rec_type not in _ALLOWED_SCAN_TYPES:
                        continue

                    rec_slug = rec.get("atom_slug")
                    if slug_filter is not None and rec_slug != slug_filter:
                        continue

                    rec_date = _ts_ms_to_local_date(rec.get("ts_ms"))
                    if rec_date != target_date:
                        continue

                    turns += 1
                    type_counts[rec_type] = type_counts.get(rec_type, 0) + 1

                    if truncated:
                        continue

                    preview = _normalize_item(_extract_record_text(rec))
                    preview, _ = _redact_secrets(preview)
                    preview, _ = _redact_home_paths(preview)
                    preview = _escape_prompt_tags(preview)
                    if _utf8_len(preview) > 512:
                        preview = _truncate_utf8(preview, 512)

                    event = {
                        "file": rel_path,
                        "line": line_no,
                        "type": rec_type,
                        "ts_ms": int(rec["ts_ms"]),
                        "atom_slug": rec_slug if isinstance(rec_slug, str) else None,
                        "preview": preview,
                    }
                    encoded_ev = json.dumps(event, ensure_ascii=False)
                    extra_cost = _utf8_len(encoded_ev) + (1 if events else 0)
                    if events_bytes + extra_cost <= args.max_bytes:
                        events.append(event)
                        events_bytes += extra_cost
                    else:
                        truncated = True
            except OSError as exc:
                raise MemoryErrorFail("E_IO", f"Failed reading JSONL file '{rel_path}': {exc}") from exc

    return EXIT_OK, {
        "ok": True,
        "status": "ok",
        "has_activity": turns > 0,
        "date": target_date,
        "slug": slug_filter,
        "sessions_dir": _redact_home_paths(str(sessions_dir))[0],
        "files_scanned": files_scanned,
        "skipped_symlinks": skipped_symlinks,
        "malformed_lines": malformed_lines,
        "oversized_lines": oversized_lines,
        "turns": turns,
        "type_counts": type_counts,
        "truncated": truncated,
        "events_bytes": events_bytes if events else 0,
        "events": events,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="memory_log.py",
        description="Deterministic pure-Markdown timeline memory CLI (supports --json on every subcommand).",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    p_init = sub.add_parser("init", help="Initialize memory.md idempotently (--json).")
    p_init.add_argument("memory_md", help="Path to memory.md.")
    p_init.add_argument("--max-recent", type=int, default=DEFAULT_MAX_RECENT, help="Configured recent window size.")
    p_init.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_read = sub.add_parser("read", help="Read pinned rules and newest timeline window (--json).")
    p_read.add_argument("memory_md", help="Path to memory.md.")
    p_read.add_argument("--max-entries", type=int, default=DEFAULT_MAX_RECENT, help="Max timeline entries to return.")
    p_read.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_BYTES, help="Max UTF-8 bytes for rendered_window.")
    p_read.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_app = sub.add_parser("append", help="Append daily bullets with strict NO_OP and secret blocking (--json).")
    p_app.add_argument("memory_md", help="Path to memory.md.")
    p_app.add_argument("--date", required=True, help="Target date in YYYY-MM-DD format.")
    p_app.add_argument("--item", action="append", default=None, help="Bullet text to append (repeatable).")
    p_app.add_argument("--items-json", default=None, help="JSON array of bullet strings to append.")
    p_app.add_argument(
        "--keep-entries",
        type=int,
        default=DEFAULT_KEEP_ENTRIES,
        help="Max timeline entries retained before rollover.",
    )
    p_app.add_argument("--dry-run", action="store_true", help="Preview changes without writing files.")
    p_app.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_pin = sub.add_parser("pin", help="Add or remove a pinned durable rule (--json).")
    p_pin.add_argument("memory_md", help="Path to memory.md.")
    p_pin.add_argument("--item", default=None, help="Durable rule to pin.")
    p_pin.add_argument("--unpin-index", type=int, default=None, help="1-indexed pinned rule to remove.")
    p_pin.add_argument("--max-pinned", type=int, default=DEFAULT_MAX_PINNED, help="Maximum pinned rules allowed.")
    p_pin.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_roll = sub.add_parser("rollover", help="Roll older timeline entries to memory-archive/YYYY-MM.md (--json).")
    p_roll.add_argument("memory_md", help="Path to memory.md.")
    p_roll.add_argument(
        "--keep-entries",
        type=int,
        default=DEFAULT_KEEP_ENTRIES,
        help="Max timeline entries retained in memory.md.",
    )
    p_roll.add_argument("--dry-run", action="store_true", help="Preview rollover without writing files.")
    p_roll.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    p_scan = sub.add_parser("scan-jsonl", help="Read-only zero-LLM JSONL activity pre-filter (--json).")
    p_scan.add_argument("sessions_dir", help="Directory containing *.jsonl session logs.")
    p_scan.add_argument("--date", required=True, help="Local date to filter (YYYY-MM-DD).")
    p_scan.add_argument("--slug", default=None, help="Optional atom_slug filter.")
    p_scan.add_argument("--max-bytes", type=int, default=DEFAULT_SCAN_MAX_BYTES, help="Max UTF-8 bytes for events.")
    p_scan.add_argument("--json", action="store_true", help="Emit structured JSON output.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))
    handlers = {
        "init": cmd_init,
        "read": cmd_read,
        "append": cmd_append,
        "pin": cmd_pin,
        "rollover": cmd_rollover,
        "scan-jsonl": cmd_scan_jsonl,
    }
    try:
        code, payload = handlers[args.command](args)
        _emit(payload, as_json)
        return code
    except MemoryErrorFail as exc:
        err_payload: dict[str, Any] = {
            "ok": False,
            "error_code": exc.code,
            "error": exc.message,
        }
        err_payload.update(exc.extra)
        _emit(err_payload, as_json)
        return EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
