#!/usr/bin/env python3
"""PreInvocation lifecycle hook: debounced context watermark reminder.

Supports default stdin hook mode and CLI mode (--input <file> --json).
Fail-open by design: any unexpected error or malformed input exits 0 with {}.
Fast-path: invocationNum != 0 returns {} immediately with zero file I/O.
"""

from __future__ import annotations

import argparse
import json
import os
import stat
import sys
import tempfile
from pathlib import Path

DEFAULT_WARN_TOKENS = 220_000
DEFAULT_HIGH_TOKENS = 350_000
DEFAULT_RESET_BELOW_TOKENS = 120_000
TAIL_BYTES = 65_536
MAX_STATE_BYTES = 65_536
MAX_STDIN_BYTES = 1_048_576
_O_NOFOLLOW = getattr(os, "O_NOFOLLOW", 0)
_OS_ROOT_SYMLINKS = frozenset({"/tmp", "/var", "/etc"})
BUCKET_RANK = {"warn": 1, "high": 2}


def _emit(payload: dict) -> int:
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\n")
    sys.stdout.flush()
    return 0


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


def _open_regular_readonly(path: Path) -> tuple[int, int] | None:
    """Open path without following symlinks and verify S_ISREG on the open fd.

    Returns (fd, st_size) or None on any missing/unsafe/non-regular target.
    """
    try:
        fd = os.open(str(path), os.O_RDONLY | _O_NOFOLLOW)
    except OSError:
        return None
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            os.close(fd)
            return None
        return fd, st.st_size
    except OSError:
        os.close(fd)
        return None


def _read_bounded_regular_bytes(path: Path, max_bytes: int) -> bytes | None:
    opened = _open_regular_readonly(path)
    if opened is None:
        return None
    fd, size = opened
    try:
        if size > max_bytes:
            return None
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, min(65_536, max_bytes + 1 - total))
            if not chunk:
                break
            chunks.append(chunk)
            total += len(chunk)
            if total > max_bytes:
                return None
        return b"".join(chunks)
    except OSError:
        return None
    finally:
        os.close(fd)


def _read_latest_prompt_tokens(transcript_path: Path) -> int | None:
    opened = _open_regular_readonly(transcript_path)
    if opened is None:
        return None
    fd, size = opened
    try:
        start = max(0, size - TAIL_BYTES)
        os.lseek(fd, start, os.SEEK_SET)
        chunks: list[bytes] = []
        remaining = TAIL_BYTES
        while remaining > 0:
            chunk = os.read(fd, remaining)
            if not chunk:
                break
            chunks.append(chunk)
            remaining -= len(chunk)
    except OSError:
        return None
    finally:
        os.close(fd)
    text = b"".join(chunks).decode("utf-8", errors="ignore")
    lines = text.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    for line in reversed(lines):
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
            return int(rec.get("input_tokens") or 0) + int(rec.get("cache_read_tokens") or 0)
        except (TypeError, ValueError):
            continue
    return None


def _is_exempt_os_root_symlink(target: Path, cur: Path) -> bool:
    return (
        target.is_absolute()
        and cur != target
        and len(cur.parts) == 2
        and str(cur) in _OS_ROOT_SYMLINKS
    )


def _is_safe_artifact_chain(path: Path) -> bool:
    """Reject symlinks or non-directories for path and every existing ancestor.

    Only explicit OS root symlinks (/tmp, /var, /etc) are exempted when
    traversed strictly as ancestors of an absolute path (never as the target
    itself, and never for relative paths).
    """
    is_abs = path.is_absolute()
    cur = path
    while True:
        if is_abs and len(cur.parts) <= 1:
            break
        if cur.parts and not _is_exempt_os_root_symlink(path, cur):
            try:
                st = os.lstat(cur)
            except FileNotFoundError:
                pass
            except OSError:
                return False
            else:
                if not stat.S_ISDIR(st.st_mode):
                    return False
        parent = cur.parent
        if parent == cur:
            break
        cur = parent
    return True


def _is_safe_state_dir(state_dir: Path) -> bool:
    return _is_safe_artifact_chain(state_dir)


def _is_safe_state_file(state_file: Path) -> bool:
    try:
        st = os.lstat(state_file)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return stat.S_ISREG(st.st_mode)


def _ensure_safe_dir(target_dir: Path) -> bool:
    if not _is_safe_artifact_chain(target_dir):
        return False
    is_abs = target_dir.is_absolute()
    missing: list[Path] = []
    cur = target_dir
    while True:
        if is_abs and len(cur.parts) <= 1:
            break
        if _is_exempt_os_root_symlink(target_dir, cur):
            if not cur.is_dir():
                return False
            break
        if not cur.parts:
            if not Path(".").is_dir():
                return False
            break
        try:
            st = os.lstat(cur)
        except FileNotFoundError:
            missing.append(cur)
            parent = cur.parent
            if parent == cur:
                break
            cur = parent
            continue
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
        break
    for directory in reversed(missing):
        try:
            os.mkdir(directory, mode=0o700)
        except FileExistsError:
            pass
        except OSError:
            return False
        try:
            st = os.lstat(directory)
        except OSError:
            return False
        if not stat.S_ISDIR(st.st_mode):
            return False
    return True


def _load_state(state_file: Path) -> dict[str, str] | None:
    if not _is_safe_state_dir(state_file.parent):
        return None
    if not _is_safe_state_file(state_file):
        return None
    try:
        os.lstat(state_file)
    except FileNotFoundError:
        return {}
    except OSError:
        return None
    raw_bytes = _read_bounded_regular_bytes(state_file, MAX_STATE_BYTES)
    if raw_bytes is None:
        return None
    try:
        data = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return {}
    if not isinstance(data, dict):
        return {}
    return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}


def _save_state(state_file: Path, state: dict[str, str]) -> bool:
    if not _ensure_safe_dir(state_file.parent):
        return False
    if not _is_safe_state_file(state_file):
        return False
    tmp_path: str | None = None
    try:
        encoded = json.dumps(state, ensure_ascii=False, sort_keys=True) + "\n"
        if len(encoded.encode("utf-8")) > MAX_STATE_BYTES:
            return False
        fd, tmp_path = tempfile.mkstemp(prefix=".cw_", suffix=".tmp", dir=str(state_file.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(encoded)
        os.replace(tmp_path, state_file)
        tmp_path = None
        return True
    except OSError:
        return False
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def evaluate(payload: dict) -> dict:
    """Evaluate a PreInvocation hook payload and return optional injectSteps notice."""
    inv = payload.get("invocationNum")
    if isinstance(inv, bool) or not isinstance(inv, int) or inv != 0:
        return {}

    conv_id = payload.get("conversationId")
    transcript_raw = payload.get("transcriptPath")
    artifact_raw = payload.get("artifactDirectoryPath")
    if not isinstance(conv_id, str) or not conv_id or "\x00" in conv_id:
        return {}
    if not isinstance(transcript_raw, str) or not transcript_raw or "\x00" in transcript_raw:
        return {}
    if not isinstance(artifact_raw, str) or not artifact_raw or "\x00" in artifact_raw:
        return {}

    artifact_path = Path(artifact_raw)
    if ".." in artifact_path.parts or not _is_safe_artifact_chain(artifact_path):
        return {}

    latest_prompt = _read_latest_prompt_tokens(Path(transcript_raw))
    if latest_prompt is None:
        return {}

    state_file = artifact_path / "scratch" / ".context_watermark_state.json"
    state = _load_state(state_file)
    if state is None:
        return {}

    warn_threshold = _read_positive_int_env(
        "AGY_WATERMARK_WARN", "HARNESS_WATERMARK_WARN", DEFAULT_WARN_TOKENS
    )
    high_threshold = _read_positive_int_env(
        "AGY_WATERMARK_HIGH", "HARNESS_WATERMARK_HIGH", DEFAULT_HIGH_TOKENS
    )
    reset_raw = _read_positive_int_env(
        "AGY_WATERMARK_RESET", "HARNESS_WATERMARK_RESET", DEFAULT_RESET_BELOW_TOKENS
    )
    reset_threshold = min(reset_raw, warn_threshold)

    if latest_prompt < reset_threshold:
        if conv_id in state:
            state.pop(conv_id, None)
            _save_state(state_file, state)
        return {}

    if latest_prompt >= high_threshold:
        bucket = "high"
    elif latest_prompt >= warn_threshold:
        bucket = "warn"
    else:
        return {}

    recorded_bucket = state.get(conv_id, "")
    if BUCKET_RANK[bucket] <= BUCKET_RANK.get(recorded_bucket, 0):
        return {}

    state[conv_id] = bucket
    if not _save_state(state_file, state):
        return {}

    return {
        "injectSteps": [
            {
                "systemMessage": {
                    "systemMessage": (
                        f"[Context Watermark Notice] Current prompt context is ~{latest_prompt // 1000}K tokens. "
                        "Finish the current subtask cleanly and advise the user to run /compact or start a "
                        "fresh conversation before opening unrelated work."
                    )
                }
            }
        ],
        "terminationBehavior": "",
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="context_watermark.py",
        description="PreInvocation hook emitting debounced context watermark notices (fail-open).",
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
        help="Emit structured JSON payload to stdout (default in hook mode).",
    )
    return parser


def _read_raw_payload(input_file: str | None) -> str | None:
    if input_file is None:
        raw = sys.stdin.read(MAX_STDIN_BYTES + 1)
        if len(raw) > MAX_STDIN_BYTES:
            return None
        return raw
    raw_bytes = _read_bounded_regular_bytes(Path(input_file), MAX_STDIN_BYTES)
    if raw_bytes is None:
        return None
    return raw_bytes.decode("utf-8")


def main(argv: list[str] | None = None) -> int:
    try:
        parser = build_parser()
        args = parser.parse_args(argv)
        raw = _read_raw_payload(args.input_file)
        if raw is None or not raw.strip():
            return _emit({})
        payload = json.loads(raw)
        if not isinstance(payload, dict):
            return _emit({})
        return _emit(evaluate(payload))
    except SystemExit:
        raise
    except Exception:
        return _emit({})


if __name__ == "__main__":
    raise SystemExit(main())
