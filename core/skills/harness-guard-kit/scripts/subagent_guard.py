#!/usr/bin/env python3
"""PreToolUse lifecycle hook: enforce short-lived subagent limits on send_message.

Supports default stdin hook mode and CLI mode (--input <file> --json).
Fail-open by design: any unexpected error or malformed input exits 0 with {"decision": "allow"}.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path

DEFAULT_MAX_TURNS = 35
DEFAULT_MAX_PROMPT = 180_000
MAX_STDIN_BYTES = 1_048_576
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
FORCE_REUSE_TOKEN = "[FORCE_REUSE]"
CONV_ID_RE = re.compile(r'"conversationId"\s*:\s*"([^"]+)"')
RECIPIENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
TRANSCRIPT_SUFFIX = (".system_generated", "logs", "transcript.jsonl")


def _emit(payload: dict) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


def _allow() -> int:
    return _emit({"decision": "allow"})


def _read_positive_int_env(primary: str, fallback: str, default: int) -> int:
    for name in (primary, fallback):
        raw = os.environ.get(name)
        if raw is None or not raw.strip():
            continue
        try:
            value = int(raw.strip())
        except ValueError:
            return default
        return value if value > 0 else default
    return default


def _normalize_arg_string(value: object) -> str:
    if not isinstance(value, str):
        return ""
    text = value.strip()
    if len(text) >= 2 and text[0] == '"' and text[-1] == '"':
        try:
            decoded = json.loads(text)
            if isinstance(decoded, str):
                return decoded.strip()
        except ValueError:
            return text[1:-1].strip()
    return text


def _is_safe_conv_id(recipient: str) -> bool:
    if not recipient or ".." in recipient:
        return False
    return RECIPIENT_RE.fullmatch(recipient) is not None


def _resolve_brain_root(transcript_path: str) -> Path:
    if transcript_path:
        p = Path(transcript_path)
        if len(p.parts) >= 5 and p.parts[-3:] == TRANSCRIPT_SUFFIX:
            return p.parents[3]
    return Path.home() / ".gemini" / "antigravity" / "brain"


def _is_real_dir(path: Path) -> bool:
    try:
        st = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISDIR(st.st_mode)


def _open_regular_readonly(path: Path):
    """Open path with O_NOFOLLOW and verify S_ISREG on the open fd."""
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        return os.fdopen(fd, "r", encoding="utf-8", errors="ignore")
    except OSError:
        os.close(fd)
        return None


def _find_spawned_type(caller_transcript: Path, recipient: str) -> tuple[bool, str]:
    """Return (was_spawned_by_caller, normalized_type_name)."""
    fh = _open_regular_readonly(caller_transcript)
    if fh is None:
        return False, ""

    spawned = False
    spawn_type = ""
    turn_tool_calls: list[dict] = []
    turn_spawn_types: list[str] = []
    turn_generics: list[dict] = []

    def _flush_turn() -> None:
        nonlocal spawned, spawn_type
        if not turn_spawn_types:
            return
        if len(turn_generics) == len(turn_tool_calls):
            for tc, gen in zip(turn_tool_calls, turn_generics):
                if tc.get("name") != "invoke_subagent":
                    continue
                content = str(gen.get("content", ""))
                if recipient in content and (
                    "Created the following subagent:" in content or CONV_ID_RE.search(content)
                ):
                    match = CONV_ID_RE.search(content)
                    if match and match.group(1) == recipient:
                        spawned = True
                        args = tc.get("args") if isinstance(tc.get("args"), dict) else {}
                        spawn_type = _normalize_arg_string(args.get("TypeName"))
                        return
        created_idx = 0
        for gen in turn_generics:
            content = str(gen.get("content", ""))
            if "Created the following subagent:" not in content:
                continue
            match = CONV_ID_RE.search(content)
            conv_id = match.group(1) if match else ""
            tname = turn_spawn_types[created_idx] if created_idx < len(turn_spawn_types) else ""
            created_idx += 1
            if conv_id == recipient:
                spawned = True
                spawn_type = tname
                return
        if len(turn_spawn_types) == 1:
            for gen in turn_generics:
                content = str(gen.get("content", ""))
                match = CONV_ID_RE.search(content)
                if match and match.group(1) == recipient:
                    spawned = True
                    spawn_type = turn_spawn_types[0]
                    return

    with fh:
        for line in fh:
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict):
                continue
            rtype = rec.get("type")
            if rtype == "PLANNER_RESPONSE":
                _flush_turn()
                if spawned:
                    return spawned, spawn_type
                tcs = rec.get("tool_calls")
                turn_tool_calls = [tc for tc in tcs if isinstance(tc, dict)] if isinstance(tcs, list) else []
                turn_spawn_types = [
                    _normalize_arg_string((tc.get("args") or {}).get("TypeName"))
                    for tc in turn_tool_calls
                    if tc.get("name") == "invoke_subagent" and isinstance(tc.get("args"), dict)
                ]
                turn_generics = []
            elif rtype == "GENERIC":
                turn_generics.append(rec)

    _flush_turn()
    return spawned, spawn_type


def _measure_subagent(fh) -> tuple[int, int]:
    """Return (planner_turns_with_tokens, latest_total_prompt_tokens) from an open fd stream."""
    turns = 0
    latest_prompt = 0
    with fh:
        for line in fh:
            if "PLANNER_RESPONSE" not in line:
                continue
            try:
                rec = json.loads(line)
            except ValueError:
                continue
            if not isinstance(rec, dict) or rec.get("type") != "PLANNER_RESPONSE":
                continue
            if "input_tokens" not in rec and "cache_read_tokens" not in rec:
                continue
            try:
                input_tokens = int(rec.get("input_tokens") or 0)
                cache_read = int(rec.get("cache_read_tokens") or 0)
            except (TypeError, ValueError):
                continue
            turns += 1
            latest_prompt = input_tokens + cache_read
    return turns, latest_prompt


def evaluate(payload: dict) -> dict:
    """Evaluate a PreToolUse send_message hook payload and return allow/deny verdict."""
    tool_call = payload.get("toolCall")
    if not isinstance(tool_call, dict):
        return {"decision": "allow"}
    args = tool_call.get("args")
    if not isinstance(args, dict):
        return {"decision": "allow"}

    recipient = args.get("Recipient")
    if not isinstance(recipient, str) or not _is_safe_conv_id(recipient):
        return {"decision": "allow"}

    message = str(args.get("Message", ""))
    if FORCE_REUSE_TOKEN in message:
        return {"decision": "allow"}

    transcript_path = payload.get("transcriptPath")
    if not isinstance(transcript_path, str) or not transcript_path or "\x00" in transcript_path:
        return {"decision": "allow"}

    caller_transcript = Path(transcript_path)
    was_spawned, spawn_type = _find_spawned_type(caller_transcript, recipient)
    if not was_spawned or spawn_type == "browser":
        return {"decision": "allow"}

    brain_root = _resolve_brain_root(transcript_path)
    recipient_dir = brain_root / recipient
    if not _is_real_dir(recipient_dir):
        return {"decision": "allow"}
    target_transcript = recipient_dir / ".system_generated" / "logs" / "transcript.jsonl"
    measure_fh = _open_regular_readonly(target_transcript)
    if measure_fh is None:
        return {"decision": "allow"}

    max_turns = _read_positive_int_env(
        "AGY_SUBAGENT_MAX_TURNS", "HARNESS_GUARD_MAX_TURNS", DEFAULT_MAX_TURNS
    )
    max_prompt = _read_positive_int_env(
        "AGY_SUBAGENT_MAX_PROMPT", "HARNESS_GUARD_MAX_PROMPT", DEFAULT_MAX_PROMPT
    )
    turns, latest_prompt = _measure_subagent(measure_fh)

    if turns >= max_turns or latest_prompt >= max_prompt:
        reason = (
            f"Subagent {recipient[:8]} has reached {turns} turns / {latest_prompt // 1000}K prompt context "
            f"(short-lived cutoff: {max_turns} turns / {max_prompt // 1000}K). "
            "Do not continue snowballing via send_message; call invoke_subagent to start a fresh clean "
            "subagent with a concise handoff summary (or include [FORCE_REUSE] in Message only when "
            "continuing an active in-place bugfix)."
        )
        return {"decision": "deny", "reason": reason}

    return {"decision": "allow"}


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="subagent_guard.py",
        description="PreToolUse hook enforcing short-lived subagent limits on send_message (fail-open).",
    )
    parser.add_argument(
        "--input",
        dest="input_file",
        default=None,
        help="Read JSON hook payload from a regular file instead of stdin.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON verdict to stdout (default in hook mode).",
    )
    return parser


def _read_raw_payload(input_file: str | None) -> str | None:
    if input_file is None:
        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            return None
        return raw
    fh = _open_regular_readonly(Path(input_file))
    if fh is None:
        return None
    with fh:
        raw = fh.read(MAX_STDIN_BYTES + 1)
    if len(raw) > MAX_STDIN_BYTES:
        return None
    return raw


def main(argv: list[str] | None = None) -> int:
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        raw = _read_raw_payload(args.input_file)
        if raw is None or not raw.strip():
            return _allow()
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return _allow()
        return _emit(evaluate(payload))
    except SystemExit:
        raise
    except Exception:
        return _allow()


if __name__ == "__main__":
    raise SystemExit(main())
