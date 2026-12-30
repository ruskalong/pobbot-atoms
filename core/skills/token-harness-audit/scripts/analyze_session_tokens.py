#!/usr/bin/env python3
"""Deterministic JSONL session token, cache-curve, subagent-tree, and harness-waste analyzer."""
# Owns: Read-only token accounting, cache-cliff detection, subagent-tree traversal, and waste diagnostics.
# Does Not Own: Session mutation, transcript repair, billing pricing estimation, or agent roster edits.
# Invariants: uncached + cached + cache_write == total_prompt; cache_hit_rate in [0.0, 1.0]; fail-closed I/O & redaction.

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import re
import stat
import sys
from collections import defaultdict
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Constants, Redaction & Safe I/O Helpers
# ---------------------------------------------------------------------------

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
CONV_ID_RE = re.compile(r'"conversationId"\s*:\s*"([0-9a-fA-F-]{36})"')
LOG_URI_RE = re.compile(r'"logAbsoluteUri"\s*:\s*"file://([^"]+)"')
SENDER_UUID_RE = re.compile(r"\bsender=([0-9a-fA-F-]{36})\b")
CREATED_AT_RE = re.compile(r"^Created At:\s*(\S+)", re.MULTILINE)
COMPLETED_AT_RE = re.compile(r"^Completed At:\s*(\S+)", re.MULTILINE)
EXIT_CODE_RE = re.compile(r"(?:Command exited with code|Exit code[:\s]+)\s*(-?\d+)", re.IGNORECASE)

_SECRET_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PEM]"),
    (re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"), "[REDACTED_PEM_HEADER]"),
    (re.compile(r"\b(Bearer|Basic)\s+[A-Za-z0-9._~+/=-]{8,}", re.IGNORECASE), r"\1 [REDACTED_TOKEN]"),
    (re.compile(r"\b(sk|pk|rk)-[A-Za-z0-9_-]{12,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{20,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\b(ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"), "[REDACTED_KEY]"),
    (re.compile(r"\bAKIA[0-9A-Z]{16}\b"), "[REDACTED_KEY]"),
    (
        re.compile(
            r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|credential)\s*([:=])\s*['\"]?([^\s'\",;}{]{4,})['\"]?"
        ),
        r"\1\2[REDACTED]",
    ),
]

_HOME_PATH_RE = re.compile(r"/(?:Users|home)/[^/\s\"'`,;)]+")
LARGE_TOOL_OUTPUT_BYTES = 16384
PROMPT_150K = 150_000
PROMPT_250K = 250_000
SEQUENTIAL_BURST_MAX_GAP_S = 90.0
TINY_DISPATCH_MAX_TURNS = 2
GIANT_SUBAGENT_MIN_TURNS = 80
GIANT_SUBAGENT_MIN_PEAK_PROMPT = PROMPT_250K
OVER_TIER_SHORT_MAX_TURNS = 5
LOW_COMPLEXITY_TYPE_PREFIXES = ("note-",)
LOW_COMPLEXITY_EXACT_TYPES = frozenset(
    {"ops-aso", "ops-promo", "ops-feishu", "ops-cf", "find-link", "review-copy", "qa-unit"}
)


class AuditInputError(Exception):
    """Fail-closed error for invalid CLI flags or unsafe/unreadable files."""


def redact_text(value: str, max_chars: int = 160) -> str:
    """Redact credentials and personal home prefixes, then normalize whitespace."""
    if not value:
        return ""
    out = value
    home_dir = os.environ.get("HOME", "")
    if home_dir and home_dir != "/":
        out = out.replace(home_dir, "$HOME")
    out = _HOME_PATH_RE.sub("$HOME", out)
    for pattern, repl in _SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    out = " ".join(out.split())
    if max_chars > 0 and len(out) > max_chars:
        out = out[: max(0, max_chars - 3)] + "..."
    return out


def validate_regular_file(path_str: str) -> Path:
    """Fail-closed check rejecting missing paths, traversal segments, symlinks, and directories."""
    if not path_str or "\x00" in path_str:
        raise AuditInputError("Input path is empty or contains invalid null byte.")
    raw = Path(path_str).expanduser()
    if ".." in raw.parts:
        raise AuditInputError(f"Path traversal segment '..' is not allowed: {redact_text(path_str, 200)}")
    try:
        st = os.lstat(raw)
    except OSError as exc:
        raise AuditInputError(f"Input file cannot be accessed: {redact_text(path_str, 200)} ({exc.strerror or exc})") from exc
    if stat.S_ISLNK(st.st_mode):
        raise AuditInputError(f"Symlink input rejected (fail-closed): {redact_text(path_str, 200)}")
    if stat.S_ISDIR(st.st_mode):
        raise AuditInputError(f"Directory input rejected (expected file): {redact_text(path_str, 200)}")
    if not stat.S_ISREG(st.st_mode):
        raise AuditInputError(f"Non-regular file rejected: {redact_text(path_str, 200)}")
    return raw


def safe_stat_size(path: Path) -> int | None:
    """Return regular file size via lstat without following symlinks."""
    try:
        st = os.lstat(path)
    except OSError:
        return None
    if stat.S_ISLNK(st.st_mode) or not stat.S_ISREG(st.st_mode):
        return None
    return int(st.st_size)


def safe_int(value: Any, default: int = 0) -> int:
    if isinstance(value, bool):
        return default
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        return int(value)
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return default
    return default


def unquote_arg(value: Any) -> Any:
    """Safely unwrap single or double JSON-encoded tool argument strings."""
    cur = value
    for _ in range(2):
        if not isinstance(cur, str):
            return cur
        stripped = cur.strip()
        if not stripped:
            return cur
        if (stripped.startswith('"') and stripped.endswith('"')) or (
            stripped.startswith("{") and stripped.endswith("}")
        ) or (stripped.startswith("[") and stripped.endswith("]")):
            try:
                cur = json.loads(stripped)
            except (json.JSONDecodeError, ValueError):
                return cur
        else:
            return cur
    return cur


def parse_timestamp_s(raw: Any) -> float | None:
    """Parse ISO-8601 strings or epoch s/ms/us/ns numbers into epoch seconds."""
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        val = float(raw)
        if val <= 0:
            return None
        if val > 1e16:
            return val / 1e9
        if val > 1e13:
            return val / 1e6
        if val > 1e11:
            return val / 1e3
        return val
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
        return parsed.timestamp()
    return None


def format_iso_utc(ts_s: float | None) -> str | None:
    if ts_s is None:
        return None
    return dt.datetime.fromtimestamp(ts_s, tz=dt.timezone.utc).isoformat().replace("+00:00", "Z")


def classify_model_tier(model_name: str | None) -> str:
    """Normalize a requested or actual model label into a coarse tier."""
    if not model_name:
        return "other"
    lower = model_name.lower()
    for tier in ("neon", "carbon", "helium", "hydrogen"):
        if tier in lower:
            return tier
    return "other"


def round_rate(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    rate = numerator / denominator
    return round(min(1.0, max(0.0, rate)), 6)


def round_pct(numerator: int, denominator: int) -> float:
    if denominator <= 0:
        return 0.0
    return round((numerator / denominator) * 100.0, 2)


def stream_jsonl_records(path: Path) -> list[dict[str, Any]]:
    """Stream JSONL objects from a validated regular file, skipping malformed lines."""
    records: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except (json.JSONDecodeError, ValueError):
                    continue
                if isinstance(obj, dict):
                    records.append(obj)
    except OSError as exc:
        raise AuditInputError(f"Failed to read file: {redact_text(str(path), 200)} ({exc.strerror or exc})") from exc
    return records


# ---------------------------------------------------------------------------
# Normalized Data Models
# ---------------------------------------------------------------------------

@dataclass
class TurnRecord:
    conversation_id: str
    step_index: int
    ts_s: float | None
    model: str
    status: str
    uncached_input: int
    cached_input: int
    cache_write: int
    output: int
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    user_intent_idx: int = 0

    @property
    def total_prompt(self) -> int:
        return self.uncached_input + self.cached_input + self.cache_write

    @property
    def hit_rate(self) -> float:
        return round_rate(self.cached_input, self.total_prompt)


@dataclass
class ToolEvent:
    conversation_id: str
    step_index: int
    tool_name: str
    target_preview: str
    raw_path: str
    line_range: str
    command_preview: str
    output_bytes: int
    duration_ms: float | None
    exit_code: int | None
    next_uncached_input_delta: int = 0


@dataclass
class ConversationTrace:
    conversation_id: str
    source_path: Path | None
    depth: int = 0
    parent_id: str | None = None
    type_name: str = "main"
    role: str = ""
    requested_model: str = ""
    turns: list[TurnRecord] = field(default_factory=list)
    user_inputs: list[dict[str, Any]] = field(default_factory=list)
    checkpoints: list[dict[str, Any]] = field(default_factory=list)
    tool_events: list[ToolEvent] = field(default_factory=list)
    spawned_children: list[dict[str, Any]] = field(default_factory=list)
    referenced_ids: list[str] = field(default_factory=list)
    first_ts_s: float | None = None
    last_ts_s: float | None = None


@dataclass
class SessionMeta:
    acp_session_ids: list[str] = field(default_factory=list)
    users: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    bindings: list[dict[str, Any]] = field(default_factory=list)
    seq_regressions: list[dict[str, Any]] = field(default_factory=list)
    created_at_s: float | None = None
    updated_at_s: float | None = None


# ---------------------------------------------------------------------------
# Adapters
# ---------------------------------------------------------------------------

def detect_format(records: list[dict[str, Any]]) -> str:
    """Detect session JSONL schema from parsed records."""
    for rec in records[:100]:
        rtype = rec.get("type")
        if rtype in ("meta", "binding") and "acp_session_id" in rec:
            return "pobbot_session"
        if rtype in ("PLANNER_RESPONSE", "USER_INPUT", "GENERIC", "SYSTEM_MESSAGE", "CHECKPOINT"):
            return "antigravity_transcript"
        if rtype == "assistant" and isinstance(rec.get("message"), dict) and "usage" in rec["message"]:
            return "claude_code"
        if rtype == "event_msg" and isinstance(rec.get("payload"), dict) and rec["payload"].get("type") == "token_count":
            return "codex_rollout"
        if rtype == "session_meta" and isinstance(rec.get("payload"), dict):
            return "codex_rollout"
        if rtype == "token_count":
            return "codex_rollout"
    for rec in records:
        if rec.get("type") == "meta" and ("session_id" in rec or "acp_session_id" in rec):
            return "pobbot_session"
    return "unknown"


def parse_pobbot_session(records: list[dict[str, Any]]) -> SessionMeta:
    """Extract ACP session bridges, user intents, errors, and binding seq regressions."""
    meta = SessionMeta()
    seen_ids: set[str] = set()
    prev_seq_by_id: dict[str, int] = {}

    for rec in records:
        rtype = rec.get("type")
        ts_s = parse_timestamp_s(rec.get("ts_ms") or rec.get("created_at_ms") or rec.get("timestamp"))
        if rtype == "meta":
            meta.created_at_s = parse_timestamp_s(rec.get("created_at_ms") or rec.get("created_at"))
            meta.updated_at_s = parse_timestamp_s(rec.get("updated_at_ms") or rec.get("updated_at"))
            acp_id = str(rec.get("acp_session_id") or "").strip()
            if acp_id and acp_id not in seen_ids:
                seen_ids.add(acp_id)
                meta.acp_session_ids.append(acp_id)
        elif rtype == "binding":
            acp_id = str(rec.get("acp_session_id") or "").strip()
            synced_seq = safe_int(rec.get("last_synced_seq"), default=-1)
            meta.bindings.append(
                {
                    "acp_session_id": acp_id,
                    "last_synced_seq": synced_seq,
                    "ts": format_iso_utc(ts_s),
                }
            )
            if acp_id and acp_id not in seen_ids:
                seen_ids.add(acp_id)
                meta.acp_session_ids.append(acp_id)
            if acp_id in prev_seq_by_id and synced_seq >= 0 and synced_seq < prev_seq_by_id[acp_id]:
                meta.seq_regressions.append(
                    {
                        "acp_session_id": acp_id,
                        "prev_seq": prev_seq_by_id[acp_id],
                        "new_seq": synced_seq,
                        "ts": format_iso_utc(ts_s),
                    }
                )
            if synced_seq >= 0:
                prev_seq_by_id[acp_id] = synced_seq
        elif rtype == "user":
            meta.users.append(
                {
                    "seq": safe_int(rec.get("seq"), default=len(meta.users) + 1),
                    "ts_s": ts_s,
                    "ts": format_iso_utc(ts_s),
                    "redacted_preview": redact_text(str(rec.get("text") or ""), 120),
                }
            )
        elif rtype == "error":
            meta.errors.append(
                {
                    "seq": safe_int(rec.get("seq"), default=-1),
                    "ts_s": ts_s,
                    "ts": format_iso_utc(ts_s),
                    "exit_code": rec.get("exit_code"),
                    "message": redact_text(str(rec.get("message") or rec.get("error") or ""), 200),
                }
            )
    return meta


def _parse_generic_duration_ms(content: str) -> float | None:
    m_start = CREATED_AT_RE.search(content)
    m_end = COMPLETED_AT_RE.search(content)
    if not m_start or not m_end:
        return None
    t0 = parse_timestamp_s(m_start.group(1))
    t1 = parse_timestamp_s(m_end.group(1))
    if t0 is None or t1 is None or t1 < t0:
        return None
    return round((t1 - t0) * 1000.0, 2)


def _derive_conv_dir(transcript_path: Path) -> Path | None:
    # Expected layout: <brain>/<conv_id>/.system_generated/logs/transcript.jsonl
    if len(transcript_path.parents) >= 3 and transcript_path.parent.name == "logs":
        if transcript_path.parents[1].name == ".system_generated":
            return transcript_path.parents[2]
    return None


def parse_antigravity_transcript(
    records: list[dict[str, Any]],
    conversation_id: str,
    source_path: Path | None = None,
    depth: int = 0,
    parent_id: str | None = None,
    type_name: str = "main",
    role: str = "",
    requested_model: str = "",
) -> ConversationTrace:
    """Parse Antigravity transcript.jsonl using verified uncached/cache_read semantics."""
    trace = ConversationTrace(
        conversation_id=conversation_id,
        source_path=source_path,
        depth=depth,
        parent_id=parent_id,
        type_name=type_name,
        role=role,
        requested_model=requested_model,
    )
    conv_dir = _derive_conv_dir(source_path) if source_path is not None else None
    pending_tool_calls: list[tuple[dict[str, Any], int, float | None, int]] = []
    pending_tool_events: list[ToolEvent] = []
    prev_plan_uncached: int | None = None

    def track_ts(ts_s: float | None) -> None:
        if ts_s is None:
            return
        if trace.first_ts_s is None or ts_s < trace.first_ts_s:
            trace.first_ts_s = ts_s
        if trace.last_ts_s is None or ts_s > trace.last_ts_s:
            trace.last_ts_s = ts_s

    for idx, rec in enumerate(records):
        rtype = rec.get("type")
        step_index = safe_int(rec.get("step_index"), default=idx)
        ts_s = parse_timestamp_s(rec.get("created_at") or rec.get("timestamp"))
        track_ts(ts_s)

        if rtype == "USER_INPUT":
            pending_tool_calls = []
            trace.user_inputs.append(
                {
                    "seq": step_index,
                    "ts_s": ts_s,
                    "ts": format_iso_utc(ts_s),
                    "redacted_preview": redact_text(str(rec.get("content") or ""), 120),
                }
            )
        elif rtype == "CHECKPOINT":
            inp = max(0, safe_int(rec.get("input_tokens")))
            cr = max(0, safe_int(rec.get("cache_read_tokens")))
            out = max(0, safe_int(rec.get("output_tokens")))
            trace.checkpoints.append(
                {
                    "step_index": step_index,
                    "ts_s": ts_s,
                    "ts": format_iso_utc(ts_s),
                    "uncached_input": inp,
                    "cached_input": cr,
                    "output": out,
                }
            )
        elif rtype == "PLANNER_RESPONSE":
            # In Antigravity transcripts, input_tokens is uncached new input and cache_read_tokens is cache read.
            inp = max(0, safe_int(rec.get("input_tokens")))
            cr = max(0, safe_int(rec.get("cache_read_tokens")))
            out = max(0, safe_int(rec.get("output_tokens")))
            model = str(rec.get("model") or "unknown").strip() or "unknown"
            status = str(rec.get("status") or "DONE").strip() or "DONE"
            tcs = rec.get("tool_calls") if isinstance(rec.get("tool_calls"), list) else []

            if pending_tool_events:
                delta = inp - prev_plan_uncached if prev_plan_uncached is not None else inp
                for ev in pending_tool_events:
                    ev.next_uncached_input_delta = delta
                pending_tool_events = []

            prev_plan_uncached = inp
            parsed_tcs = [tc for tc in tcs if isinstance(tc, dict)]
            pending_tool_calls = [
                (tc, step_index, ts_s, call_idx)
                for call_idx, tc in enumerate(parsed_tcs)
            ]
            turn = TurnRecord(
                conversation_id=conversation_id,
                step_index=step_index,
                ts_s=ts_s,
                model=model,
                status=status,
                uncached_input=inp,
                cached_input=cr,
                cache_write=0,
                output=out,
                tool_calls=parsed_tcs,
            )
            trace.turns.append(turn)

            for tc in parsed_tcs:
                if tc.get("name") == "send_message":
                    args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                    recipient = str(unquote_arg(args.get("Recipient", "")) or "").strip()
                    if UUID_RE.match(recipient):
                        trace.referenced_ids.append(recipient)
        elif rtype == "GENERIC":
            content = str(rec.get("content") or "")
            if pending_tool_calls:
                tc, planner_step_index, planner_ts_s, call_order = pending_tool_calls.pop(0)
            else:
                tc, planner_step_index, planner_ts_s, call_order = {}, step_index, ts_s, 0
            tool_name = str(tc.get("name") or "unknown")
            args = tc.get("args") if isinstance(tc.get("args"), dict) else {}

            output_bytes = len(content.encode("utf-8", errors="replace"))
            if rec.get("truncated_fields") and conv_dir is not None:
                step_out = conv_dir / ".system_generated" / "steps" / str(step_index) / "output.txt"
                disk_bytes = safe_stat_size(step_out)
                if disk_bytes is not None and disk_bytes > output_bytes:
                    output_bytes = disk_bytes

            duration_ms = _parse_generic_duration_ms(content)
            exit_code: int | None = None
            m_exit = EXIT_CODE_RE.search(content)
            if m_exit:
                exit_code = safe_int(m_exit.group(1), default=0)

            raw_path = ""
            line_range = ""
            command_preview = ""
            target_preview = ""

            if tool_name == "read_file":
                raw_path = str(unquote_arg(args.get("Path", "")) or "")
                start_ln = unquote_arg(args.get("StartLine"))
                end_ln = unquote_arg(args.get("EndLine"))
                if start_ln is not None or end_ln is not None:
                    line_range = f"{start_ln or 1}-{end_ln or 'EOF'}"
                target_preview = redact_text(raw_path, 140)
            elif tool_name == "run_command":
                cmd = str(unquote_arg(args.get("CommandLine", "")) or "")
                command_preview = redact_text(cmd, 140)
                target_preview = command_preview
            elif tool_name == "invoke_subagent":
                sub_type = str(unquote_arg(args.get("TypeName", "")) or "").strip()
                sub_role = str(unquote_arg(args.get("Role", "")) or "").strip()
                sub_model = str(unquote_arg(args.get("Model", "")) or "").strip()
                target_preview = redact_text(f"{sub_type} ({sub_model})", 120)
                found_ids = CONV_ID_RE.findall(content)
                for cid in found_ids:
                    trace.spawned_children.append(
                        {
                            "conversation_id": cid,
                            "type_name": sub_type or "subagent",
                            "role": sub_role,
                            "requested_model": sub_model,
                            "parent_id": conversation_id,
                            "step_index": planner_step_index,
                            "ts_s": planner_ts_s,
                            "call_order": call_order,
                        }
                    )
                for uri in LOG_URI_RE.findall(content):
                    m_uuid = re.search(r"/brain/([0-9a-fA-F-]{36})/", uri)
                    if m_uuid and m_uuid.group(1) not in found_ids:
                        trace.referenced_ids.append(m_uuid.group(1))
            elif tool_name == "send_message":
                recipient = str(unquote_arg(args.get("Recipient", "")) or "").strip()
                target_preview = redact_text(f"recipient={recipient}", 100)
            else:
                target_preview = redact_text(content[:120], 100)

            ev = ToolEvent(
                conversation_id=conversation_id,
                step_index=step_index,
                tool_name=tool_name,
                target_preview=target_preview,
                raw_path=raw_path,
                line_range=line_range,
                command_preview=command_preview,
                output_bytes=output_bytes,
                duration_ms=duration_ms,
                exit_code=exit_code,
            )
            trace.tool_events.append(ev)
            pending_tool_events.append(ev)
        elif rtype == "SYSTEM_MESSAGE":
            content = str(rec.get("content") or "")
            for sender in SENDER_UUID_RE.findall(content):
                if UUID_RE.match(sender):
                    trace.referenced_ids.append(sender)

    return trace


def parse_claude_code(records: list[dict[str, Any]], source_path: Path) -> ConversationTrace:
    """Parse Claude Code JSONL transcripts."""
    trace = ConversationTrace(conversation_id=source_path.stem, source_path=source_path)
    for idx, rec in enumerate(records):
        rtype = rec.get("type")
        ts_s = parse_timestamp_s(rec.get("timestamp") or rec.get("created_at"))
        if ts_s is not None:
            trace.first_ts_s = ts_s if trace.first_ts_s is None else min(trace.first_ts_s, ts_s)
            trace.last_ts_s = ts_s if trace.last_ts_s is None else max(trace.last_ts_s, ts_s)

        if rtype == "user":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            content = msg.get("content", rec.get("content", ""))
            if isinstance(content, list):
                content = " ".join(str(b.get("text", "")) for b in content if isinstance(b, dict))
            trace.user_inputs.append(
                {
                    "seq": idx + 1,
                    "ts_s": ts_s,
                    "ts": format_iso_utc(ts_s),
                    "redacted_preview": redact_text(str(content), 120),
                }
            )
        elif rtype == "assistant":
            msg = rec.get("message") if isinstance(rec.get("message"), dict) else {}
            usage = msg.get("usage") if isinstance(msg.get("usage"), dict) else None
            if not usage:
                continue
            inp = max(0, safe_int(usage.get("input_tokens")))
            cr = max(0, safe_int(usage.get("cache_read_input_tokens")))
            cw = max(0, safe_int(usage.get("cache_creation_input_tokens")))
            out = max(0, safe_int(usage.get("output_tokens")))
            model = str(msg.get("model") or "claude").strip() or "claude"
            trace.turns.append(
                TurnRecord(
                    conversation_id=trace.conversation_id,
                    step_index=idx + 1,
                    ts_s=ts_s,
                    model=model,
                    status="DONE",
                    uncached_input=inp,
                    cached_input=cr,
                    cache_write=cw,
                    output=out,
                )
            )
    return trace


def parse_codex_rollout(records: list[dict[str, Any]], source_path: Path) -> ConversationTrace:
    """Parse Codex/OpenAI rollout JSONL where input_tokens INCLUDES cached_input_tokens."""
    trace = ConversationTrace(conversation_id=source_path.stem, source_path=source_path)
    model_name = "codex"
    last_total_snapshot: dict[str, int] | None = None
    saw_last_usage = False

    for idx, rec in enumerate(records):
        ts_s = parse_timestamp_s(rec.get("timestamp") or rec.get("created_at"))
        if ts_s is not None:
            trace.first_ts_s = ts_s if trace.first_ts_s is None else min(trace.first_ts_s, ts_s)
            trace.last_ts_s = ts_s if trace.last_ts_s is None else max(trace.last_ts_s, ts_s)

        rtype = rec.get("type")
        payload = rec.get("payload") if isinstance(rec.get("payload"), dict) else {}
        if rtype == "session_meta" and payload.get("model"):
            model_name = str(payload["model"])
            continue

        if rtype == "event_msg" and payload.get("type") == "user_message":
            trace.user_inputs.append(
                {
                    "seq": idx + 1,
                    "ts_s": ts_s,
                    "ts": format_iso_utc(ts_s),
                    "redacted_preview": redact_text(str(payload.get("message") or ""), 120),
                }
            )
            continue

        info: dict[str, Any] | None = None
        if rtype == "event_msg" and payload.get("type") == "token_count":
            raw_info = payload.get("info")
            if isinstance(raw_info, dict):
                info = raw_info
        elif rtype == "token_count":
            raw_info = rec.get("info")
            if isinstance(raw_info, dict):
                info = raw_info

        if not info:
            continue
        last_usage = info.get("last_token_usage")
        total_usage = info.get("total_token_usage")
        if isinstance(total_usage, dict):
            last_total_snapshot = {
                "input_tokens": max(0, safe_int(total_usage.get("input_tokens"))),
                "cached_input_tokens": max(0, safe_int(total_usage.get("cached_input_tokens"))),
                "output_tokens": max(0, safe_int(total_usage.get("output_tokens"))),
            }
        if isinstance(last_usage, dict):
            saw_last_usage = True
            total_in = max(0, safe_int(last_usage.get("input_tokens")))
            cached_in = max(0, safe_int(last_usage.get("cached_input_tokens")))
            uncached_in = max(0, total_in - cached_in)
            out = max(0, safe_int(last_usage.get("output_tokens")))
            trace.turns.append(
                TurnRecord(
                    conversation_id=trace.conversation_id,
                    step_index=idx + 1,
                    ts_s=ts_s,
                    model=model_name,
                    status="DONE",
                    uncached_input=uncached_in,
                    cached_input=cached_in,
                    cache_write=0,
                    output=out,
                )
            )

    if not saw_last_usage and last_total_snapshot is not None:
        total_in = last_total_snapshot["input_tokens"]
        cached_in = last_total_snapshot["cached_input_tokens"]
        trace.turns.append(
            TurnRecord(
                conversation_id=trace.conversation_id,
                step_index=1,
                ts_s=trace.last_ts_s,
                model=model_name,
                status="DONE",
                uncached_input=max(0, total_in - cached_in),
                cached_input=cached_in,
                cache_write=0,
                output=last_total_snapshot["output_tokens"],
            )
        )
    return trace


# ---------------------------------------------------------------------------
# TreeResolver
# ---------------------------------------------------------------------------

def _transcript_path_for(brain_root: Path, conv_id: str) -> Path:
    return brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"


def resolve_antigravity_tree(
    root_ids: list[str],
    brain_root: Path,
    max_depth: int,
    preloaded_root: ConversationTrace | None = None,
) -> tuple[list[ConversationTrace], list[str], list[str]]:
    """Recursively resolve subagent transcripts with cycle guard and max-depth limit."""
    traces: list[ConversationTrace] = []
    found_paths: list[str] = []
    missing_paths: list[str] = []
    visited: set[str] = set()

    queue: list[dict[str, Any]] = []
    if preloaded_root is not None:
        visited.add(preloaded_root.conversation_id)
        traces.append(preloaded_root)
        if preloaded_root.source_path is not None:
            found_paths.append(redact_text(str(preloaded_root.source_path), 240))
        _enqueue_children(preloaded_root, queue, visited, max_depth)
    else:
        for rid in root_ids:
            if rid and rid not in visited:
                visited.add(rid)
                queue.append(
                    {
                        "conversation_id": rid,
                        "depth": 0,
                        "parent_id": None,
                        "type_name": "main",
                        "role": "",
                        "requested_model": "",
                    }
                )

    while queue:
        item = queue.pop(0)
        cid = item["conversation_id"]
        depth = item["depth"]
        tpath = _transcript_path_for(brain_root, cid)
        if safe_stat_size(tpath) is None:
            missing_paths.append(redact_text(str(tpath), 240))
            continue
        found_paths.append(redact_text(str(tpath), 240))
        recs = stream_jsonl_records(tpath)
        trace = parse_antigravity_transcript(
            recs,
            conversation_id=cid,
            source_path=tpath,
            depth=depth,
            parent_id=item["parent_id"],
            type_name=item["type_name"],
            role=item["role"],
            requested_model=item["requested_model"],
        )
        traces.append(trace)
        _enqueue_children(trace, queue, visited, max_depth)

    return traces, found_paths, missing_paths


def _enqueue_children(
    trace: ConversationTrace,
    queue: list[dict[str, Any]],
    visited: set[str],
    max_depth: int,
) -> None:
    if trace.depth >= max_depth:
        return
    spawned_map: dict[str, dict[str, str]] = {}
    for ch in trace.spawned_children:
        cid = ch["conversation_id"]
        if cid and cid not in visited and cid not in spawned_map:
            spawned_map[cid] = ch
            visited.add(cid)
            queue.append(
                {
                    "conversation_id": cid,
                    "depth": trace.depth + 1,
                    "parent_id": trace.conversation_id,
                    "type_name": ch["type_name"],
                    "role": ch["role"],
                    "requested_model": ch["requested_model"],
                }
            )
    for ref_id in trace.referenced_ids:
        if ref_id and ref_id not in visited:
            visited.add(ref_id)
            queue.append(
                {
                    "conversation_id": ref_id,
                    "depth": trace.depth + 1,
                    "parent_id": trace.conversation_id,
                    "type_name": "linked",
                    "role": "",
                    "requested_model": "",
                }
            )


# ---------------------------------------------------------------------------
# Analyzers
# ---------------------------------------------------------------------------

def _summarize_turns(turns: list[TurnRecord]) -> dict[str, Any]:
    uncached = sum(t.uncached_input for t in turns)
    cached = sum(t.cached_input for t in turns)
    cwrite = sum(t.cache_write for t in turns)
    total_prompt = uncached + cached + cwrite
    output = sum(t.output for t in turns)
    return {
        "turns": len(turns),
        "uncached_input": uncached,
        "cached_input": cached,
        "cache_write": cwrite,
        "total_prompt": total_prompt,
        "output": output,
        "overall_cache_hit_rate": round_rate(cached, total_prompt),
        "effective_uncached_ratio": round_rate(uncached, total_prompt),
    }


def _compute_zero_cache_stats(turns: list[TurnRecord]) -> dict[str, Any]:
    """Count consecutive and total turns with 0% cache hit rate (total_prompt > 0)."""
    streaks: list[dict[str, Any]] = []
    cur_start: int | None = None
    cur_end: int | None = None
    cur_len = 0
    cur_uncached = 0
    total_zero = 0
    total_uncached = 0

    def flush() -> None:
        nonlocal cur_start, cur_end, cur_len, cur_uncached
        if cur_len > 0 and cur_start is not None and cur_end is not None:
            streaks.append(
                {
                    "start_step": cur_start,
                    "end_step": cur_end,
                    "length": cur_len,
                    "uncached_tokens": cur_uncached,
                }
            )
        cur_start = None
        cur_end = None
        cur_len = 0
        cur_uncached = 0

    for turn in turns:
        if turn.total_prompt > 0 and turn.cached_input == 0:
            total_zero += 1
            total_uncached += turn.uncached_input
            if cur_len == 0:
                cur_start = turn.step_index
            cur_end = turn.step_index
            cur_len += 1
            cur_uncached += turn.uncached_input
        else:
            flush()
    flush()

    max_streak = max((s["length"] for s in streaks), default=0)
    return {
        "max_streak": max_streak,
        "total_zero_cache_turns": total_zero,
        "uncached_tokens_total": total_uncached,
        "streaks": streaks,
    }


def build_subagent_zero_cache_summary(traces: list[ConversationTrace]) -> dict[str, Any]:
    """Aggregate zero-cache turn statistics across all subagent traces."""
    total_zero = 0
    total_uncached = 0
    max_streak_any = 0
    by_subagent: list[dict[str, Any]] = []

    for tr in traces:
        if tr.depth == 0:
            continue
        stats = _compute_zero_cache_stats(tr.turns)
        if stats["total_zero_cache_turns"] > 0:
            total_zero += stats["total_zero_cache_turns"]
            total_uncached += stats["uncached_tokens_total"]
            max_streak_any = max(max_streak_any, stats["max_streak"])
            by_subagent.append(
                {
                    "conversation_id": tr.conversation_id,
                    "type_name": redact_text(tr.type_name, 80),
                    "zero_cache_turns": stats["total_zero_cache_turns"],
                    "max_consecutive_streak": stats["max_streak"],
                    "uncached_tokens": stats["uncached_tokens_total"],
                }
            )
    by_subagent.sort(key=lambda x: (-x["zero_cache_turns"], -x["uncached_tokens"], x["conversation_id"]))
    return {
        "total_zero_cache_turns": total_zero,
        "uncached_tokens_total": total_uncached,
        "max_streak_any_subagent": max_streak_any,
        "by_subagent": by_subagent,
    }


def build_cache_curve(
    main_trace: ConversationTrace | None,
    cliff_drop: float,
    all_traces: list[ConversationTrace] | None = None,
) -> dict[str, Any]:
    """Compute per-turn hit-rate curve, cache cliffs, and zero-cache turn streaks."""
    subagent_zero = build_subagent_zero_cache_summary(all_traces or [])
    if main_trace is None:
        return {
            "main_turns": [],
            "cache_cliffs": [],
            "consecutive_zero_cache_turns": _compute_zero_cache_stats([]),
            "subagent_zero_cache_turns": subagent_zero,
        }
    checkpoint_ts = [cp["ts_s"] for cp in main_trace.checkpoints if cp.get("ts_s") is not None]
    checkpoint_steps = [cp["step_index"] for cp in main_trace.checkpoints]

    main_turns: list[dict[str, Any]] = []
    cache_cliffs: list[dict[str, Any]] = []
    prev: TurnRecord | None = None

    for turn in main_trace.turns:
        is_cliff = False
        if prev is not None and prev.total_prompt > 0 and turn.total_prompt > 0:
            drop = prev.hit_rate - turn.hit_rate
            if drop >= cliff_drop and (turn.total_prompt >= 500 or prev.hit_rate >= 0.5):
                is_cliff = True
                gap_s = (
                    round(turn.ts_s - prev.ts_s, 2)
                    if turn.ts_s is not None and prev.ts_s is not None
                    else None
                )
                crossed_ckpt = any(prev.step_index < cs < turn.step_index for cs in checkpoint_steps) or any(
                    prev.ts_s is not None and turn.ts_s is not None and prev.ts_s <= ct <= turn.ts_s
                    for ct in checkpoint_ts
                )
                if crossed_ckpt:
                    cause = "compaction_checkpoint"
                elif gap_s is not None and gap_s >= 300:
                    cause = "idle_ttl_expiry"
                elif turn.total_prompt - prev.total_prompt > prev.total_prompt * 0.25:
                    cause = "prompt_growth_spike"
                else:
                    cause = "prefix_mutation_or_rebind"
                cache_cliffs.append(
                    {
                        "step_index": turn.step_index,
                        "ts": format_iso_utc(turn.ts_s),
                        "prev_hit_rate": prev.hit_rate,
                        "hit_rate": turn.hit_rate,
                        "prev_total_prompt": prev.total_prompt,
                        "total_prompt": turn.total_prompt,
                        "uncached_spike": turn.uncached_input - prev.uncached_input,
                        "gap_seconds": gap_s,
                        "likely_cause": cause,
                    }
                )
        main_turns.append(
            {
                "step_index": turn.step_index,
                "ts": format_iso_utc(turn.ts_s),
                "total_prompt": turn.total_prompt,
                "uncached_input": turn.uncached_input,
                "cached_input": turn.cached_input,
                "hit_rate": turn.hit_rate,
                "status": turn.status,
                "is_cache_cliff": is_cliff,
            }
        )
        prev = turn

    return {
        "main_turns": main_turns,
        "cache_cliffs": cache_cliffs,
        "consecutive_zero_cache_turns": _compute_zero_cache_stats(main_trace.turns),
        "subagent_zero_cache_turns": subagent_zero,
    }


def build_user_intent_timeline(
    session_meta: SessionMeta | None,
    main_trace: ConversationTrace | None,
) -> list[dict[str, Any]]:
    """Slice main conversation turns into user intent segments."""
    intents_src: list[dict[str, Any]] = []
    if session_meta and session_meta.users:
        intents_src = session_meta.users
    elif main_trace and main_trace.user_inputs:
        intents_src = main_trace.user_inputs

    if not intents_src:
        return []

    segments: list[dict[str, Any]] = []
    for idx, u in enumerate(intents_src):
        segments.append(
            {
                "idx": idx,
                "seq": u.get("seq", idx + 1),
                "ts": u.get("ts"),
                "redacted_preview": u.get("redacted_preview", ""),
                "turn_range": None,
                "turns": 0,
                "subagents_spawned": 0,
                "uncached_input": 0,
                "cached_input": 0,
                "output": 0,
                "canceled_turns": 0,
                "interrupted_or_error": False,
                "_steps": [],
                "_ts_s": u.get("ts_s"),
            }
        )

    if main_trace is not None:
        # Assign each turn to the latest intent whose timestamp <= turn.ts + 2s (or step order fallback).
        intent_ts = [s["_ts_s"] for s in segments]
        all_have_ts = all(t is not None for t in intent_ts)
        for turn in main_trace.turns:
            seg_idx = 0
            if all_have_ts and turn.ts_s is not None:
                for i, its in enumerate(intent_ts):
                    if its is not None and its <= turn.ts_s + 2.0:
                        seg_idx = i
            else:
                for i, s in enumerate(segments):
                    if turn.step_index >= safe_int(s["seq"], default=0):
                        seg_idx = i
            turn.user_intent_idx = seg_idx
            seg = segments[seg_idx]
            seg["turns"] += 1
            seg["uncached_input"] += turn.uncached_input
            seg["cached_input"] += turn.cached_input
            seg["output"] += turn.output
            seg["_steps"].append(turn.step_index)
            if turn.status.upper() == "CANCELED":
                seg["canceled_turns"] += 1
                seg["interrupted_or_error"] = True
            for tc in turn.tool_calls:
                if tc.get("name") == "invoke_subagent":
                    seg["subagents_spawned"] += 1

    if session_meta and session_meta.errors:
        for err in session_meta.errors:
            ets = err.get("ts_s")
            target_idx = 0
            if ets is not None:
                for i, seg in enumerate(segments):
                    if seg["_ts_s"] is not None and seg["_ts_s"] <= ets:
                        target_idx = i
            segments[target_idx]["interrupted_or_error"] = True

    cleaned: list[dict[str, Any]] = []
    for seg in segments:
        steps = seg.pop("_steps")
        seg.pop("_ts_s")
        seg["turn_range"] = [min(steps), max(steps)] if steps else None
        cleaned.append(seg)
    return cleaned


def build_model_tier_breakdown(all_turns: list[TurnRecord]) -> dict[str, Any]:
    """Aggregate usage by exact model name and coarse tier."""
    by_model: dict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "uncached_input": 0, "cached_input": 0, "output": 0}
    )
    by_tier: dict[str, dict[str, int]] = defaultdict(
        lambda: {"calls": 0, "uncached_input": 0, "cached_input": 0, "output": 0}
    )
    grand_uncached = sum(t.uncached_input for t in all_turns)

    for turn in all_turns:
        model = turn.model or "unknown"
        tier = classify_model_tier(model)
        for bucket in (by_model[model], by_tier[tier]):
            bucket["calls"] += 1
            bucket["uncached_input"] += turn.uncached_input
            bucket["cached_input"] += turn.cached_input
            bucket["output"] += turn.output

    def finalize(mapping: dict[str, dict[str, int]]) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for key in sorted(mapping.keys()):
            val = mapping[key]
            out[key] = {
                **val,
                "share_of_uncached_pct": round_pct(val["uncached_input"], grand_uncached),
            }
        return out

    return {"by_model": finalize(by_model), "by_tier": finalize(by_tier)}


def _duplicate_reads_for_trace(trace: ConversationTrace) -> list[dict[str, Any]]:
    grouped: dict[str, list[ToolEvent]] = defaultdict(list)
    for ev in trace.tool_events:
        if ev.tool_name == "read_file" and ev.raw_path:
            grouped[ev.raw_path].append(ev)
    dups: list[dict[str, Any]] = []
    for raw_path, events in grouped.items():
        if len(events) >= 2:
            dups.append(
                {
                    "conversation_id": trace.conversation_id,
                    "path_preview": redact_text(raw_path, 140),
                    "read_count": len(events),
                    "line_ranges": [e.line_range or "full" for e in events],
                    "estimated_bytes": sum(e.output_bytes for e in events),
                }
            )
    return dups


def _failed_commands_for_trace(trace: ConversationTrace) -> list[dict[str, Any]]:
    grouped: dict[str, list[ToolEvent]] = defaultdict(list)
    for ev in trace.tool_events:
        if ev.tool_name == "run_command" and ev.exit_code is not None and ev.exit_code != 0:
            key = ev.command_preview or f"step_{ev.step_index}"
            grouped[key].append(ev)
    results: list[dict[str, Any]] = []
    for cmd_preview, events in grouped.items():
        results.append(
            {
                "conversation_id": trace.conversation_id,
                "command_preview": cmd_preview,
                "fail_count": len(events),
                "exit_codes": [int(e.exit_code) for e in events if e.exit_code is not None],
                "steps": [e.step_index for e in events],
                "is_retry_cluster": len(events) >= 2,
            }
        )
    return results


def build_subagent_tree(
    traces: list[ConversationTrace],
    grand_prompt: int,
    grand_uncached: int,
    dup_counts_by_cid: dict[str, int],
    fail_counts_by_cid: dict[str, int],
) -> list[dict[str, Any]]:
    """Build flat subagent tree list sorted by depth and prompt volume."""
    nodes: list[dict[str, Any]] = []
    for trace in traces:
        if trace.depth == 0:
            continue
        summary = _summarize_turns(trace.turns)
        actual_models = sorted({t.model for t in trace.turns if t.model})
        tier_src = trace.requested_model or (actual_models[0] if actual_models else "")
        canceled_count = sum(1 for t in trace.turns if t.status.upper() == "CANCELED")
        zero_cache_stats = _compute_zero_cache_stats(trace.turns)
        nodes.append(
            {
                "conversation_id": trace.conversation_id,
                "depth": trace.depth,
                "parent_id": trace.parent_id,
                "type_name": trace.type_name,
                "role": trace.role,
                "requested_model": trace.requested_model,
                "actual_models": actual_models,
                "model_tier": classify_model_tier(tier_src),
                "turns": summary["turns"],
                "canceled_turns": canceled_count,
                "uncached_input": summary["uncached_input"],
                "cached_input": summary["cached_input"],
                "output": summary["output"],
                "total_prompt": summary["total_prompt"],
                "share_of_grand_total_prompt_pct": round_pct(summary["total_prompt"], grand_prompt),
                "share_of_grand_total_uncached_pct": round_pct(summary["uncached_input"], grand_uncached),
                "cache_hit_rate": summary["overall_cache_hit_rate"],
                "zero_cache_turns": zero_cache_stats["total_zero_cache_turns"],
                "max_consecutive_zero_cache_turns": zero_cache_stats["max_streak"],
                "duplicate_file_read_count": dup_counts_by_cid.get(trace.conversation_id, 0),
                "failed_command_count": fail_counts_by_cid.get(trace.conversation_id, 0),
            }
        )
    nodes.sort(key=lambda n: (n["depth"], -n["total_prompt"], n["conversation_id"]))
    return nodes


def build_waste_diagnostics(
    main_trace: ConversationTrace | None,
    all_traces: list[ConversationTrace],
    session_meta: SessionMeta | None,
    top_n: int,
) -> tuple[dict[str, Any], dict[str, int], dict[str, int]]:
    """Compute canceled sunk tokens, tool bloat, duplicate reads, retries, pressure, and boundary checks."""
    def canceled_bucket(turns: list[TurnRecord]) -> dict[str, Any]:
        c_turns = [t for t in turns if t.status.upper() == "CANCELED"]
        return {
            "count": len(c_turns),
            "sunk_uncached_input": sum(t.uncached_input for t in c_turns),
            "sunk_cached_input": sum(t.cached_input for t in c_turns),
            "sunk_output": sum(t.output for t in c_turns),
            "steps": [
                {"conversation_id": t.conversation_id, "step_index": t.step_index}
                for t in c_turns
            ],
        }

    all_turns = [t for tr in all_traces for t in tr.turns]
    canceled_turns = {
        "main": canceled_bucket(main_trace.turns if main_trace else []),
        "total": canceled_bucket(all_turns),
    }

    acp_rebinds_and_errors = {
        "error_count": len(session_meta.errors) if session_meta else 0,
        "errors": session_meta.errors if session_meta else [],
        "rebind_count": len(session_meta.bindings) if session_meta else 0,
        "seq_regressions": session_meta.seq_regressions if session_meta else [],
        "bindings": session_meta.bindings if session_meta else [],
    }

    all_events = [ev for tr in all_traces for ev in tr.tool_events]
    top_bloat_events = sorted(
        all_events,
        key=lambda e: (-e.output_bytes, -e.next_uncached_input_delta, e.step_index),
    )[:top_n]
    top_tool_bloat = [
        {
            "conversation_id": e.conversation_id,
            "step_index": e.step_index,
            "tool_name": e.tool_name,
            "target_preview": e.target_preview,
            "output_bytes": e.output_bytes,
            "duration_ms": e.duration_ms,
            "next_uncached_input_delta": e.next_uncached_input_delta,
        }
        for e in top_bloat_events
    ]

    duplicate_file_reads: list[dict[str, Any]] = []
    dup_counts_by_cid: dict[str, int] = {}
    failed_command_retries: list[dict[str, Any]] = []
    fail_counts_by_cid: dict[str, int] = {}

    for tr in all_traces:
        dups = _duplicate_reads_for_trace(tr)
        duplicate_file_reads.extend(dups)
        dup_counts_by_cid[tr.conversation_id] = sum(d["read_count"] - 1 for d in dups)

        fails = _failed_commands_for_trace(tr)
        failed_command_retries.extend(fails)
        fail_counts_by_cid[tr.conversation_id] = sum(f["fail_count"] for f in fails)

    duplicate_file_reads.sort(key=lambda d: (-d["read_count"], -d["estimated_bytes"]))
    failed_command_retries.sort(key=lambda f: (-f["fail_count"], f["command_preview"]))

    # Compaction & context pressure
    main_peak = max((t.total_prompt for t in main_trace.turns), default=0) if main_trace else 0
    sub_peaks: list[dict[str, Any]] = []
    for tr in all_traces:
        if tr.depth == 0:
            continue
        peak = max((t.total_prompt for t in tr.turns), default=0)
        if peak > 0:
            sub_peaks.append({"conversation_id": tr.conversation_id, "type_name": tr.type_name, "peak_prompt": peak})
    sub_peaks.sort(key=lambda x: -x["peak_prompt"])

    turns_over_150k = sum(1 for t in all_turns if t.total_prompt >= PROMPT_150K)
    turns_over_250k = sum(1 for t in all_turns if t.total_prompt >= PROMPT_250K)
    est_resend_150k = sum(max(0, t.total_prompt - PROMPT_150K) for t in all_turns if t.total_prompt >= PROMPT_150K)
    est_resend_250k = sum(max(0, t.total_prompt - PROMPT_250K) for t in all_turns if t.total_prompt >= PROMPT_250K)
    all_ckpts = [cp for tr in all_traces for cp in tr.checkpoints]
    ckpt_tokens = {
        "uncached_input": sum(cp["uncached_input"] for cp in all_ckpts),
        "cached_input": sum(cp["cached_input"] for cp in all_ckpts),
        "output": sum(cp["output"] for cp in all_ckpts),
    }

    compaction_and_context_pressure = {
        "main_peak_prompt": main_peak,
        "subagent_top5_peaks": sub_peaks[:5],
        "turns_over_150k": turns_over_150k,
        "turns_over_250k": turns_over_250k,
        "estimated_resend_overhead_over_150k": est_resend_150k,
        "estimated_resend_overhead_over_250k": est_resend_250k,
        "checkpoint_count": len(all_ckpts),
        "checkpoint_tokens": ckpt_tokens,
    }

    # Main agent boundary checks (did orchestrator run heavy file reads / commands directly?)
    main_events = main_trace.tool_events if main_trace else []
    direct_reads = [e for e in main_events if e.tool_name == "read_file"]
    direct_cmds = [e for e in main_events if e.tool_name == "run_command"]
    heavy_direct = [e for e in (direct_reads + direct_cmds) if e.output_bytes >= LARGE_TOOL_OUTPUT_BYTES]
    heavy_direct.sort(key=lambda e: -e.output_bytes)
    main_agent_boundary_checks = {
        "direct_read_file_count": len(direct_reads),
        "direct_run_command_count": len(direct_cmds),
        "large_tool_output_count": len(heavy_direct),
        "total_direct_tool_bytes": sum(e.output_bytes for e in (direct_reads + direct_cmds)),
        "large_outputs": [
            {
                "step_index": e.step_index,
                "tool_name": e.tool_name,
                "target_preview": e.target_preview,
                "output_bytes": e.output_bytes,
            }
            for e in heavy_direct[:top_n]
        ],
    }

    waste = {
        "canceled_turns": canceled_turns,
        "acp_rebinds_and_errors": acp_rebinds_and_errors,
        "top_tool_bloat": top_tool_bloat,
        "duplicate_file_reads": duplicate_file_reads[:top_n],
        "failed_command_retries": failed_command_retries[:top_n],
        "compaction_and_context_pressure": compaction_and_context_pressure,
        "main_agent_boundary_checks": main_agent_boundary_checks,
    }
    return waste, dup_counts_by_cid, fail_counts_by_cid


# ---------------------------------------------------------------------------
# Orchestration & CLI
# ---------------------------------------------------------------------------

def _is_low_complexity_type(type_name: str) -> bool:
    normalized = type_name.strip().lower()
    if normalized in LOW_COMPLEXITY_EXACT_TYPES:
        return True
    return any(normalized.startswith(prefix) for prefix in LOW_COMPLEXITY_TYPE_PREFIXES)


def _child_dispatch_status(child_trace: ConversationTrace | None) -> str:
    if child_trace is None:
        return "missing"
    if not child_trace.turns:
        return "empty"
    canceled = sum(1 for t in child_trace.turns if t.status.upper() == "CANCELED")
    if canceled == len(child_trace.turns):
        return "canceled"
    if canceled > 0:
        return "has_canceled"
    return "done"


def analyze_dispatch_trace(
    all_traces: list[ConversationTrace],
    input_path_str: str,
    detected_format: str,
    measurement_mode: str,
    session_duration_s: float,
    sequential_gap_s: float = SEQUENTIAL_BURST_MAX_GAP_S,
) -> dict[str, Any]:
    """Pure analyzer producing dispatch timeline, parallelism, split, and routing diagnostics."""
    trace_by_id = {tr.conversation_id: tr for tr in all_traces}
    raw_spawns: list[dict[str, Any]] = []
    for tr in all_traces:
        for ch in tr.spawned_children:
            raw_spawns.append(
                {
                    "conversation_id": str(ch.get("conversation_id") or ""),
                    "parent_id": str(ch.get("parent_id") or tr.conversation_id),
                    "parent_depth": tr.depth,
                    "step_index": safe_int(ch.get("step_index"), default=0),
                    "ts_s": ch.get("ts_s") if isinstance(ch.get("ts_s"), (int, float)) else None,
                    "call_order": safe_int(ch.get("call_order"), default=0),
                    "type_name": redact_text(str(ch.get("type_name") or "subagent"), 80),
                    "role": redact_text(str(ch.get("role") or ""), 120),
                    "requested_model": redact_text(str(ch.get("requested_model") or ""), 100),
                }
            )

    raw_spawns.sort(
        key=lambda item: (
            item["ts_s"] is None,
            item["ts_s"] if item["ts_s"] is not None else 0.0,
            item["parent_depth"],
            item["step_index"],
            item["call_order"],
            item["conversation_id"],
        )
    )

    batch_id_map: dict[tuple[str, int], str] = {}
    batches: dict[str, list[dict[str, Any]]] = {}
    dispatch_timeline: list[dict[str, Any]] = []

    for sp in raw_spawns:
        batch_key = (sp["parent_id"], sp["step_index"])
        if batch_key not in batch_id_map:
            batch_id = f"batch_{len(batch_id_map) + 1}"
            batch_id_map[batch_key] = batch_id
            batches[batch_id] = []
        batch_id = batch_id_map[batch_key]

        child_trace = trace_by_id.get(sp["conversation_id"])
        child_turns = len(child_trace.turns) if child_trace is not None else 0
        child_prompt = sum(t.total_prompt for t in child_trace.turns) if child_trace is not None else 0
        actual_models = sorted({t.model for t in child_trace.turns if t.model}) if child_trace is not None else []
        tier_src = sp["requested_model"] or (actual_models[0] if actual_models else "")
        model_tier = classify_model_tier(tier_src)
        status = _child_dispatch_status(child_trace)

        event = {
            "step_index": sp["step_index"],
            "ts": format_iso_utc(sp["ts_s"]),
            "conversation_id": sp["conversation_id"],
            "type_name": sp["type_name"],
            "role": sp["role"],
            "requested_model": sp["requested_model"],
            "model_tier": model_tier,
            "turns": child_turns,
            "prompt_tokens": child_prompt,
            "status": status,
            "parallel_batch_id": batch_id,
        }
        dispatch_timeline.append(event)
        batches[batch_id].append(
            {
                "event": event,
                "parent_id": sp["parent_id"],
                "ts_s": sp["ts_s"],
            }
        )

    total_invocations = len(dispatch_timeline)
    batch_sizes = [len(items) for items in batches.values()]
    total_batches = len(batch_sizes)
    parallel_batches = sum(1 for sz in batch_sizes if sz >= 2)
    single_dispatch_batches = sum(1 for sz in batch_sizes if sz == 1)
    max_batch_concurrency = max(batch_sizes, default=0)
    avg_batch_size = round(total_invocations / total_batches, 2) if total_batches > 0 else 0.0

    # Detect short-interval contiguous single-dispatch bursts per parent.
    batches_by_parent: dict[str, list[tuple[str, list[dict[str, Any]]]]] = defaultdict(list)
    for bid, items in batches.items():
        batches_by_parent[items[0]["parent_id"]].append((bid, items))

    sequential_bursts: list[dict[str, Any]] = []
    for parent_id, p_batches in batches_by_parent.items():
        cur_run: list[tuple[str, dict[str, Any]]] = []
        gaps: list[float] = []

        def flush_burst() -> None:
            nonlocal cur_run, gaps
            if len(cur_run) >= 2:
                ts_vals = [entry["ts_s"] for _, entry in cur_run if entry["ts_s"] is not None]
                span_s = round(ts_vals[-1] - ts_vals[0], 2) if len(ts_vals) >= 2 else 0.0
                sequential_bursts.append(
                    {
                        "parent_id": parent_id,
                        "batch_ids": [bid for bid, _ in cur_run],
                        "step_indices": [entry["event"]["step_index"] for _, entry in cur_run],
                        "type_names": [entry["event"]["type_name"] for _, entry in cur_run],
                        "count": len(cur_run),
                        "span_seconds": span_s,
                        "max_gap_seconds": round(max(gaps), 2) if gaps else 0.0,
                    }
                )
            cur_run = []
            gaps = []

        for bid, items in p_batches:
            if len(items) != 1:
                flush_burst()
                continue
            entry = items[0]
            if not cur_run:
                cur_run.append((bid, entry))
                continue
            prev_ts = cur_run[-1][1]["ts_s"]
            cur_ts = entry["ts_s"]
            if prev_ts is not None and cur_ts is not None and 0.0 <= (cur_ts - prev_ts) <= sequential_gap_s:
                gaps.append(cur_ts - prev_ts)
                cur_run.append((bid, entry))
            else:
                flush_burst()
                cur_run.append((bid, entry))
        flush_burst()

    # Split signals grouped by type_name (invocations >= 2).
    total_subagent_prompt = sum(ev["prompt_tokens"] for ev in dispatch_timeline)
    by_type: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for ev in dispatch_timeline:
        by_type[ev["type_name"]].append(ev)

    split_signals: list[dict[str, Any]] = []
    for type_name, events in by_type.items():
        if len(events) < 2:
            continue
        distinct_roles = sorted({ev["role"] for ev in events if ev["role"]})
        distinct_role_count = len(distinct_roles)
        invocations = len(events)
        if invocations >= 4 and distinct_role_count >= 2:
            signal_level = "strong"
        elif invocations >= 2 and distinct_role_count >= 2:
            signal_level = "watch"
        else:
            signal_level = "normal"
        type_prompt = sum(ev["prompt_tokens"] for ev in events)
        split_signals.append(
            {
                "type_name": type_name,
                "invocations": invocations,
                "share_of_invocations_pct": round_pct(invocations, total_invocations),
                "distinct_roles": distinct_roles,
                "distinct_role_count": distinct_role_count,
                "total_turns": sum(ev["turns"] for ev in events),
                "total_prompt_tokens": type_prompt,
                "share_of_subagent_prompt_pct": round_pct(type_prompt, total_subagent_prompt),
                "signal_level": signal_level,
            }
        )
    split_signals.sort(key=lambda s: (-s["invocations"], -s["total_prompt_tokens"], s["type_name"]))

    # Granularity and routing audit.
    tiny_dispatches = [
        {
            "conversation_id": ev["conversation_id"],
            "step_index": ev["step_index"],
            "type_name": ev["type_name"],
            "role": ev["role"],
            "turns": ev["turns"],
            "prompt_tokens": ev["prompt_tokens"],
            "model_tier": ev["model_tier"],
        }
        for ev in dispatch_timeline
        if ev["status"] != "missing" and ev["turns"] <= TINY_DISPATCH_MAX_TURNS
    ]

    giant_long_lived_subagents: list[dict[str, Any]] = []
    for tr in all_traces:
        if tr.depth == 0:
            continue
        turn_count = len(tr.turns)
        peak_prompt = max((t.total_prompt for t in tr.turns), default=0)
        reasons: list[str] = []
        if turn_count >= GIANT_SUBAGENT_MIN_TURNS:
            reasons.append("turns>=80")
        if peak_prompt >= GIANT_SUBAGENT_MIN_PEAK_PROMPT:
            reasons.append("peak_prompt>=250k")
        if reasons:
            actual_models = sorted({t.model for t in tr.turns if t.model})
            tier_src = tr.requested_model or (actual_models[0] if actual_models else "")
            giant_long_lived_subagents.append(
                {
                    "conversation_id": tr.conversation_id,
                    "type_name": redact_text(tr.type_name, 80),
                    "role": redact_text(tr.role, 120),
                    "turns": turn_count,
                    "peak_prompt": peak_prompt,
                    "total_prompt": sum(t.total_prompt for t in tr.turns),
                    "model_tier": classify_model_tier(tier_src),
                    "reasons": reasons,
                }
            )
    giant_long_lived_subagents.sort(key=lambda g: (-g["turns"], -g["peak_prompt"], g["conversation_id"]))

    by_type_role: dict[tuple[str, str], list[dict[str, Any]]] = defaultdict(list)
    for ev in dispatch_timeline:
        by_type_role[(ev["type_name"], ev["role"])].append(ev)

    duplicate_role_dispatches = [
        {
            "type_name": type_name,
            "role": role,
            "count": len(events),
            "step_indices": [ev["step_index"] for ev in events],
            "conversation_ids": [ev["conversation_id"] for ev in events],
            "parallel_batch_ids": [ev["parallel_batch_id"] for ev in events],
        }
        for (type_name, role), events in sorted(by_type_role.items())
        if len(events) >= 2
    ]

    over_tiered_dispatches: list[dict[str, Any]] = []
    for ev in dispatch_timeline:
        if ev["model_tier"] != "neon":
            continue
        reasons = []
        if ev["status"] != "missing" and ev["turns"] <= OVER_TIER_SHORT_MAX_TURNS:
            reasons.append("short_task_on_neon")
        if _is_low_complexity_type(ev["type_name"]):
            reasons.append("low_complexity_role_on_neon")
        if reasons:
            over_tiered_dispatches.append(
                {
                    "conversation_id": ev["conversation_id"],
                    "step_index": ev["step_index"],
                    "type_name": ev["type_name"],
                    "role": ev["role"],
                    "requested_model": ev["requested_model"],
                    "model_tier": ev["model_tier"],
                    "turns": ev["turns"],
                    "prompt_tokens": ev["prompt_tokens"],
                    "reasons": reasons,
                }
            )

    return {
        "meta": {
            "input_path": redact_text(input_path_str, 240),
            "detected_format": detected_format,
            "measurement_mode": measurement_mode,
            "total_subagent_invocations": total_invocations,
            "unique_type_names": len(by_type),
            "session_duration_s": session_duration_s,
        },
        "dispatch_timeline": dispatch_timeline,
        "parallelism_audit": {
            "total_batches": total_batches,
            "parallel_batches": parallel_batches,
            "single_dispatch_batches": single_dispatch_batches,
            "max_batch_concurrency": max_batch_concurrency,
            "avg_batch_size": avg_batch_size,
            "sequential_bursts": sequential_bursts,
        },
        "split_signals": split_signals,
        "granularity_and_routing_audit": {
            "tiny_dispatches": tiny_dispatches,
            "giant_long_lived_subagents": giant_long_lived_subagents,
            "duplicate_role_dispatches": duplicate_role_dispatches,
            "over_tiered_dispatches": over_tiered_dispatches,
        },
    }


def analyze_path(
    input_path_str: str,
    brain_root_str: str | None,
    max_depth: int,
    top_n: int,
    cache_cliff_drop: float,
    mode: str = "full",
) -> dict[str, Any]:
    """Run full read-only token and harness diagnostics on a session/transcript JSONL."""
    if mode not in ("full", "trace"):
        raise AuditInputError(f"Unsupported mode: {mode}")
    if max_depth < 0:
        raise AuditInputError("--max-depth must be >= 0.")
    if top_n <= 0:
        raise AuditInputError("--top-n must be > 0.")
    if not (0.0 < cache_cliff_drop <= 1.0):
        raise AuditInputError("--cache-cliff-drop must be in (0, 1].")

    input_path = validate_regular_file(input_path_str)
    brain_root = Path(brain_root_str).expanduser() if brain_root_str else Path.home() / ".gemini" / "antigravity-cli" / "brain"

    records = stream_jsonl_records(input_path)
    detected_format = detect_format(records)

    session_meta: SessionMeta | None = None
    all_traces: list[ConversationTrace] = []
    found_transcripts: list[str] = []
    missing_transcripts: list[str] = []

    if detected_format == "pobbot_session":
        session_meta = parse_pobbot_session(records)
        if session_meta.acp_session_ids:
            all_traces, found_transcripts, missing_transcripts = resolve_antigravity_tree(
                root_ids=session_meta.acp_session_ids,
                brain_root=brain_root,
                max_depth=max_depth,
            )
    elif detected_format == "antigravity_transcript":
        conv_dir = _derive_conv_dir(input_path)
        conv_id = conv_dir.name if conv_dir is not None else input_path.stem
        inferred_brain = conv_dir.parent if conv_dir is not None and not brain_root_str else brain_root
        root_trace = parse_antigravity_transcript(records, conversation_id=conv_id, source_path=input_path, depth=0)
        all_traces, found_transcripts, missing_transcripts = resolve_antigravity_tree(
            root_ids=[conv_id],
            brain_root=inferred_brain,
            max_depth=max_depth,
            preloaded_root=root_trace,
        )
    elif detected_format == "claude_code":
        trace = parse_claude_code(records, source_path=input_path)
        all_traces = [trace]
        found_transcripts = [redact_text(str(input_path), 240)]
    elif detected_format == "codex_rollout":
        trace = parse_codex_rollout(records, source_path=input_path)
        all_traces = [trace]
        found_transcripts = [redact_text(str(input_path), 240)]

    main_trace = next((t for t in all_traces if t.depth == 0), None)
    sub_traces = [t for t in all_traces if t.depth > 0]
    all_turns = [t for tr in all_traces for t in tr.turns]
    sub_turns = [t for tr in sub_traces for t in tr.turns]

    if found_transcripts and not missing_transcripts and all_turns:
        measurement_mode = "exact"
    elif found_transcripts and missing_transcripts and all_turns:
        measurement_mode = "mixed"
    elif found_transcripts and not missing_transcripts and detected_format != "pobbot_session" and records:
        measurement_mode = "exact"
    else:
        measurement_mode = "estimated_only"

    main_summary = _summarize_turns(main_trace.turns if main_trace else [])
    sub_summary = _summarize_turns(sub_turns)
    grand_summary = _summarize_turns(all_turns)

    ts_candidates: list[float] = []
    if session_meta:
        if session_meta.created_at_s is not None:
            ts_candidates.append(session_meta.created_at_s)
        if session_meta.updated_at_s is not None:
            ts_candidates.append(session_meta.updated_at_s)
    for tr in all_traces:
        if tr.first_ts_s is not None:
            ts_candidates.append(tr.first_ts_s)
        if tr.last_ts_s is not None:
            ts_candidates.append(tr.last_ts_s)
    duration_s = round(max(ts_candidates) - min(ts_candidates), 2) if len(ts_candidates) >= 2 else 0.0

    trace_audit = analyze_dispatch_trace(
        all_traces=all_traces,
        input_path_str=str(input_path),
        detected_format=detected_format,
        measurement_mode=measurement_mode,
        session_duration_s=duration_s,
    )
    if mode == "trace":
        return trace_audit

    waste_diagnostics, dup_counts_by_cid, fail_counts_by_cid = build_waste_diagnostics(
        main_trace=main_trace,
        all_traces=all_traces,
        session_meta=session_meta,
        top_n=top_n,
    )
    subagent_tree = build_subagent_tree(
        traces=all_traces,
        grand_prompt=grand_summary["total_prompt"],
        grand_uncached=grand_summary["uncached_input"],
        dup_counts_by_cid=dup_counts_by_cid,
        fail_counts_by_cid=fail_counts_by_cid,
    )

    return {
        "meta": {
            "input_path": redact_text(str(input_path), 240),
            "detected_format": detected_format,
            "measurement_mode": measurement_mode,
            "linked_transcripts": {
                "found": found_transcripts,
                "missing": missing_transcripts,
            },
            "session_duration_s": duration_s,
            "total_turns": len(all_turns),
            "total_subagents": len(sub_traces),
        },
        "user_intent_timeline": build_user_intent_timeline(session_meta, main_trace),
        "token_summary": {
            "main": main_summary,
            "subagents_total": sub_summary,
            "grand_total": grand_summary,
        },
        "cache_curve": build_cache_curve(main_trace, cliff_drop=cache_cliff_drop, all_traces=all_traces),
        "subagent_tree": subagent_tree,
        "model_tier_breakdown": build_model_tier_breakdown(all_turns),
        "waste_diagnostics": waste_diagnostics,
        "trace_audit": trace_audit,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic session token, cache-curve, subagent-tree, and harness-waste analyzer."
    )
    parser.add_argument("--input", required=True, help="Path to session or transcript JSONL file.")
    parser.add_argument("--brain-root", default=None, help="Optional Antigravity brain directory root.")
    parser.add_argument("--max-depth", type=int, default=4, help="Maximum subagent recursion depth (default: 4).")
    parser.add_argument("--top-n", type=int, default=10, help="Top-N entries for bloat/waste lists (default: 10).")
    parser.add_argument(
        "--cache-cliff-drop",
        type=float,
        default=0.35,
        help="Minimum cache hit-rate drop between consecutive turns to flag a cliff (default: 0.35).",
    )
    parser.add_argument(
        "--mode",
        choices=("full", "trace"),
        default="full",
        help="Output mode: full (default, includes trace_audit) or trace (compact dispatch trace audit).",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report to stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        report = analyze_path(
            input_path_str=args.input,
            brain_root_str=args.brain_root,
            max_depth=args.max_depth,
            top_n=args.top_n,
            cache_cliff_drop=args.cache_cliff_drop,
            mode=args.mode,
        )
    except AuditInputError as exc:
        if args.json:
            print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False))
        else:
            print(f"ERROR: {exc}", file=sys.stderr)
        return 1

    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
    elif args.mode == "trace":
        meta = report["meta"]
        pa = report["parallelism_audit"]
        print(
            f"format={meta['detected_format']} mode={meta['measurement_mode']} "
            f"invocations={meta['total_subagent_invocations']} "
            f"types={meta['unique_type_names']} batches={pa['total_batches']} "
            f"parallel={pa['parallel_batches']} bursts={len(pa['sequential_bursts'])} "
            f"splits={len(report['split_signals'])}"
        )
    else:
        meta = report["meta"]
        gt = report["token_summary"]["grand_total"]
        print(
            f"format={meta['detected_format']} mode={meta['measurement_mode']} "
            f"turns={meta['total_turns']} subagents={meta['total_subagents']} "
            f"prompt={gt['total_prompt']} uncached={gt['uncached_input']} "
            f"cached={gt['cached_input']} output={gt['output']} "
            f"hit_rate={gt['overall_cache_hit_rate']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
