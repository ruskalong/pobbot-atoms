#!/usr/bin/env python3
"""Language-agnostic code bloat and mixed-concern scanner (Python 3 stdlib only)."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

VERSION = "1.1.0"

DEFAULT_EXTENSIONS = (
    ".rs",
    ".swift",
    ".ts",
    ".tsx",
    ".js",
    ".mjs",
    ".cjs",
    ".html",
    ".css",
    ".py",
    ".go",
    ".c",
    ".h",
    ".kt",
    ".java",
)

DEFAULT_MAX_INLINE_SCRIPT_LINES = 150
DEFAULT_MAX_INLINE_STYLE_LINES = 150

NON_JS_SCRIPT_TYPES = {
    "application/json",
    "application/ld+json",
    "importmap",
    "text/plain",
    "text/template",
    "text/x-template",
    "text/html",
}

HTML_TOKEN_RE = re.compile(r"<!--|<(script|style)\b", re.IGNORECASE)
HTML_ATTR_RE = re.compile(
    r"""(?:^|\s)([A-Za-z_:][\w:.-]*)(?:\s*=\s*(?:"([^"]*)"|'([^']*)'|([^\s"'=<>`]+)))?"""
)
CLOSE_SCRIPT_RE = re.compile(r"</script\s*>", re.IGNORECASE)
CLOSE_STYLE_RE = re.compile(r"</style\s*>", re.IGNORECASE)

DEFAULT_IGNORE_DIRS = {
    ".git",
    "node_modules",
    "target",
    "dist",
    "build",
    ".build",
    "DerivedData",
    "__pycache__",
    ".venv",
    "venv",
    "vendor",
    ".next",
    ".wrangler",
    "Pods",
}

IMPORT_LINE_RE = re.compile(
    r"^\s*(?:import\b|from\s+\S+\s+import\b|use\s+|#include\s+|extern\s+crate\s+|"
    r"(?:const|let|var)\s+.*=\s*require\s*\()"
)

LAYER_PATTERNS: dict[str, re.Pattern[str]] = {
    "ui": re.compile(
        r"\b(?:SwiftUI|UIKit|AppKit|WatchKit|WidgetKit|react|react-dom|vue|svelte|"
        r"solid-js|tkinter|PyQt\d?|PySide\d?|compose|android\.widget|android\.view|"
        r"javax\.swing|egui|iced|gtk|tauri)\b",
        re.IGNORECASE,
    ),
    "io": re.compile(
        r"(?:\bstd::fs\b|\btokio::fs\b|\bpathlib\b|\bshutil\b|\btempfile\b|"
        r"\bjava\.io\b|\bjava\.nio\b|\bFileManager\b|\bfs/promises\b|"
        r"['\"](?:node:)?fs['\"]|['\"](?:node:)?path['\"]|\bimport\s+os\b|"
        r"\bfrom\s+os\b|\bos/filepath\b|\"os\"|\"io\"|\"io/fs\"|\bstdio\.h\b)",
    ),
    "db": re.compile(
        r"\b(?:sqlite3?|rusqlite|sqlx|diesel|sea_orm|CoreData|SwiftData|GRDB|"
        r"prisma|drizzle|sequelize|typeorm|mongoose|sqlalchemy|psycopg\d?|pymysql|"
        r"database/sql|gorm|room|jdbc|duckdb|postgres|mysql|redis|mongodb)\b",
        re.IGNORECASE,
    ),
    "network": re.compile(
        r"\b(?:URLSession|CFNetwork|Network|reqwest|hyper|ureq|tonic|grpc|axios|"
        r"node-fetch|undici|urllib|requests|httpx|aiohttp|net/http|okhttp|retrofit|"
        r"websocket|ws|socket|curl|fetch|http\.client|arpa/inet\.h|sys/socket\.h)\b",
        re.IGNORECASE,
    ),
}

FUNC_PATTERNS: dict[str, list[re.Pattern[str]]] = {
    ".rs": [re.compile(r"\b(?:pub(?:\([^)]*\))?\s+)?(?:async\s+)?(?:unsafe\s+)?fn\s+([A-Za-z_][A-Za-z0-9_]*)")],
    ".swift": [re.compile(r"\b(?:func|init)\s*([A-Za-z_][A-Za-z0-9_]*)?")],
    ".go": [re.compile(r"\bfunc\s+(?:\([^)]*\)\s*)?([A-Za-z_][A-Za-z0-9_]*)")],
    ".kt": [re.compile(r"\bfun\s+(?:<[^>]+>\s*)?([A-Za-z_][A-Za-z0-9_]*)")],
    ".ts": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>"),
        re.compile(r"^\s*(?:(?:public|private|protected|static|async)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*(?::[^{;]+)?\{"),
    ],
    ".tsx": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>"),
        re.compile(r"^\s*(?:(?:public|private|protected|static|async)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*(?::[^{;]+)?\{"),
    ],
    ".js": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"),
        re.compile(r"^\s*(?:(?:static|async)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*\{"),
    ],
    ".mjs": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"),
        re.compile(r"^\s*(?:(?:static|async)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*\{"),
    ],
    ".cjs": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"),
        re.compile(r"^\s*(?:(?:static|async)\s+)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*\{"),
    ],
    ".java": [
        re.compile(r"^\s*(?:(?:public|private|protected|static|final|synchronized|abstract)\s+)+[\w<>\[\]]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:throws\s+[\w,\s]+)?\{"),
    ],
    ".c": [
        re.compile(r"^\s*(?:static\s+|inline\s+|extern\s+)*[\w\s\*]+?\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*\{"),
    ],
    ".h": [
        re.compile(r"^\s*(?:static\s+|inline\s+)+[\w\s\*]+?\b([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*\{"),
    ],
}

CONTROL_KEYWORDS = {
    "if",
    "for",
    "while",
    "switch",
    "catch",
    "else",
    "return",
    "sizeof",
    "do",
    "match",
    "guard",
    "func",
    "function",
}


def _strip_comments_and_strings(line: str, in_block_comment: bool) -> tuple[str, bool]:
    """Strip single-line/block comments and string literals while keeping braces intact."""
    out: list[str] = []
    i = 0
    n = len(line)
    in_str: str | None = None
    while i < n:
        ch = line[i]
        nxt = line[i + 1] if i + 1 < n else ""
        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
            else:
                i += 1
            continue
        if in_str is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == in_str:
                in_str = None
            i += 1
            continue
        if ch == "/" and nxt == "/":
            break
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue
        if ch in ('"', "'", "`"):
            in_str = ch
            i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out), in_block_comment


def _scan_python_functions(text: str, max_fn_lines: int) -> list[dict[str, Any]]:
    oversized: list[dict[str, Any]] = []
    try:
        tree = ast.parse(text)
    except SyntaxError:
        return oversized
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            end_lineno = getattr(node, "end_lineno", None)
            if end_lineno is None:
                continue
            length = end_lineno - node.lineno + 1
            if length > max_fn_lines:
                oversized.append(
                    {
                        "name": node.name,
                        "start_line": node.lineno,
                        "end_line": end_lineno,
                        "line_count": length,
                    }
                )
    oversized.sort(key=lambda f: (-f["line_count"], f["start_line"], f["name"]))
    return oversized


def _scan_brace_functions(
    lines: list[str], ext: str, max_fn_lines: int
) -> list[dict[str, Any]]:
    patterns = FUNC_PATTERNS.get(ext, [])
    if not patterns:
        return []
    oversized: list[dict[str, Any]] = []
    brace_depth = 0
    in_block = False
    stack: list[tuple[str, int, int]] = []  # (name, start_line, open_depth)
    pending: tuple[str, int] | None = None
    pending_ttl = 0

    for idx, raw_line in enumerate(lines, start=1):
        code, in_block = _strip_comments_and_strings(raw_line, in_block)
        stripped = code.strip()
        if not stripped:
            if pending_ttl > 0:
                pending_ttl -= 1
                if pending_ttl == 0:
                    pending = None
            continue

        # Detect candidate function signature before consuming braces on this line.
        if pending is None:
            for pat in patterns:
                m = pat.search(raw_line)
                if m:
                    raw_name = m.group(1) if m.lastindex and m.group(1) else "init"
                    if raw_name in CONTROL_KEYWORDS:
                        continue
                    if stripped.endswith(";") and "{" not in code:
                        continue
                    pending = (raw_name, idx)
                    pending_ttl = 4
                    break

        for ch in code:
            if ch == "{":
                brace_depth += 1
                if pending is not None:
                    stack.append((pending[0], pending[1], brace_depth))
                    pending = None
                    pending_ttl = 0
            elif ch == "}":
                while stack and stack[-1][2] == brace_depth:
                    fn_name, start_line, _ = stack.pop()
                    length = idx - start_line + 1
                    if length > max_fn_lines:
                        oversized.append(
                            {
                                "name": fn_name,
                                "start_line": start_line,
                                "end_line": idx,
                                "line_count": length,
                            }
                        )
                if brace_depth > 0:
                    brace_depth -= 1

        if pending is not None:
            if ";" in code:
                pending = None
                pending_ttl = 0
            else:
                pending_ttl -= 1
                if pending_ttl <= 0:
                    pending = None

    oversized.sort(key=lambda f: (-f["line_count"], f["start_line"], f["name"]))
    return oversized


def _detect_layers(lines: list[str], ext: str) -> dict[str, list[int]]:
    layers: dict[str, list[int]] = {}
    in_go_import_block = False
    for idx, line in enumerate(lines, start=1):
        stripped = line.strip()
        is_import = False
        if ext == ".go":
            if stripped.startswith("import ("):
                in_go_import_block = True
                continue
            if in_go_import_block:
                if stripped == ")":
                    in_go_import_block = False
                    continue
                is_import = bool(stripped)
        if not is_import:
            is_import = bool(IMPORT_LINE_RE.search(line))
        if not is_import:
            continue
        for layer_name, pat in LAYER_PATTERNS.items():
            if pat.search(line):
                layers.setdefault(layer_name, []).append(idx)
    return layers


def _is_mixed_concerns(layers: dict[str, list[int]]) -> bool:
    names = set(layers.keys())
    if "ui" in names and (names & {"io", "db", "network"}):
        return True
    return len(names) >= 3


def _parse_html_attrs(raw_attrs: str) -> dict[str, str]:
    attrs: dict[str, str] = {}
    for m in HTML_ATTR_RE.finditer(raw_attrs):
        key = m.group(1).lower()
        val = m.group(2) if m.group(2) is not None else (
            m.group(3) if m.group(3) is not None else (m.group(4) or "")
        )
        attrs[key] = val.strip()
    return attrs


def _find_tag_end(text: str, start: int) -> int:
    """Return index of the closing '>' for an HTML start tag, respecting quotes."""
    quote: str | None = None
    i = start
    n = len(text)
    while i < n:
        ch = text[i]
        if quote is not None:
            if ch == quote:
                quote = None
        else:
            if ch in ('"', "'"):
                quote = ch
            elif ch == ">":
                return i
        i += 1
    return -1


def _extract_html_inline_blocks(text: str) -> dict[str, Any]:
    """Extract inline <script> and <style> blocks from HTML while ignoring comments."""
    script_blocks: list[dict[str, Any]] = []
    style_blocks: list[dict[str, Any]] = []
    pos = 0
    n = len(text)
    while pos < n:
        m = HTML_TOKEN_RE.search(text, pos)
        if not m:
            break
        token = m.group(0)
        if token == "<!--":
            end_comment = text.find("-->", m.end())
            if end_comment == -1:
                break
            pos = end_comment + 3
            continue

        tag = m.group(1).lower()
        gt_idx = _find_tag_end(text, m.end())
        if gt_idx == -1:
            break
        raw_attrs = text[m.end():gt_idx]
        if raw_attrs.rstrip().endswith("/"):
            pos = gt_idx + 1
            continue

        content_start = gt_idx + 1
        close_re = CLOSE_SCRIPT_RE if tag == "script" else CLOSE_STYLE_RE
        close_m = close_re.search(text, content_start)
        if not close_m:
            break
        content_end = close_m.start()
        pos = close_m.end()

        attrs = _parse_html_attrs(raw_attrs)
        if tag == "script":
            if "src" in attrs:
                continue
            script_type = attrs.get("type", "").split(";", 1)[0].strip().lower()
            if script_type in NON_JS_SCRIPT_TYPES:
                continue

        inner = text[content_start:content_end]
        if not inner.strip():
            block_lines = 0
        else:
            block_lines = len(inner.strip("\r\n").splitlines())
        start_line = text.count("\n", 0, content_start) + 1
        block = {"start_line": start_line, "line_count": block_lines, "content": inner}
        if tag == "script":
            script_blocks.append(block)
        else:
            style_blocks.append(block)

    inline_script_lines = sum(b["line_count"] for b in script_blocks)
    inline_style_lines = sum(b["line_count"] for b in style_blocks)
    return {
        "script_blocks": script_blocks,
        "style_blocks": style_blocks,
        "script_block_count": sum(1 for b in script_blocks if b["line_count"] > 0),
        "style_block_count": sum(1 for b in style_blocks if b["line_count"] > 0),
        "inline_script_lines": inline_script_lines,
        "inline_style_lines": inline_style_lines,
    }


def _scan_html_functions(
    script_blocks: list[dict[str, Any]], max_fn_lines: int
) -> list[dict[str, Any]]:
    oversized: list[dict[str, Any]] = []
    for block in script_blocks:
        if block["line_count"] == 0:
            continue
        lines = block["content"].splitlines()
        offset = block["start_line"] - 1
        for fn in _scan_brace_functions(lines, ".js", max_fn_lines):
            oversized.append(
                {
                    "name": fn["name"],
                    "start_line": fn["start_line"] + offset,
                    "end_line": fn["end_line"] + offset,
                    "line_count": fn["line_count"],
                }
            )
    oversized.sort(key=lambda f: (-f["line_count"], f["start_line"], f["name"]))
    return oversized


def _build_split_recommendations(
    line_count: int,
    max_file_lines: int,
    hard_file_lines: int,
    oversized_fns: list[dict[str, Any]],
    layers: dict[str, list[int]],
    mixed: bool,
    inline_flags: list[str] | None = None,
) -> list[str]:
    recs: list[str] = []
    if inline_flags:
        if "oversized_inline_script" in inline_flags:
            recs.append("extract_inline_script_to_js_module")
        if "oversized_inline_style" in inline_flags:
            recs.append("extract_inline_style_to_css_file")
        if "mixed_html_css_js_monolith" in inline_flags:
            recs.append("split_html_css_js_monolith")
    if mixed:
        if "ui" in layers:
            recs.append("extract_ui_view_from_side_effects")
        if "io" in layers:
            recs.append("extract_filesystem_io_adapter")
        if "db" in layers:
            recs.append("extract_repository_db_layer")
        if "network" in layers:
            recs.append("extract_network_client")
    if oversized_fns:
        recs.append("decompose_oversized_functions")
    if line_count > hard_file_lines:
        recs.append("split_file_by_feature_urgent")
    elif line_count > max_file_lines:
        recs.append("split_file_by_subresponsibility")
    return recs


def _is_safe_rel_path(rel: str) -> bool:
    if not rel or "\x00" in rel or rel.startswith("/") or rel.startswith("\\"):
        return False
    parts = rel.replace("\\", "/").split("/")
    return all(part not in ("", ".", "..") for part in parts)


def _reject_if_symlink(path: Path, label: str) -> None:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return
    except OSError as exc:
        raise ValueError(f"cannot inspect {label} '{path}': {exc}") from exc
    if stat.S_ISLNK(st.st_mode):
        raise ValueError(f"{label} must not be a symlink: {path}")


def _load_baseline(path: Path) -> dict[str, int]:
    _reject_if_symlink(path, "baseline")
    if not path.exists():
        raise ValueError(f"baseline file not found: {path}")
    if not path.is_file():
        raise ValueError(f"baseline path is not a regular file: {path}")
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ValueError(f"invalid baseline JSON '{path}': {exc}") from exc
    if not isinstance(raw, dict):
        raise ValueError("baseline JSON must be an object mapping relative paths to line counts")
    validated: dict[str, int] = {}
    for key, val in raw.items():
        if not isinstance(key, str) or not _is_safe_rel_path(key):
            raise ValueError(f"invalid relative path in baseline: {key!r}")
        if isinstance(val, bool) or not isinstance(val, int) or val <= 0:
            raise ValueError(f"invalid line count for '{key}' in baseline: {val!r}")
        validated[key] = val
    return validated


def _write_baseline(path: Path, hard_files_map: dict[str, int]) -> None:
    _reject_if_symlink(path, "baseline output")
    if path.exists() and path.is_dir():
        raise ValueError(f"baseline output path is a directory: {path}")
    if not path.parent.is_dir():
        raise ValueError(f"baseline output parent directory not found: {path.parent}")
    payload = json.dumps(dict(sorted(hard_files_map.items())), indent=2, sort_keys=True) + "\n"
    tmp_path: str | None = None
    try:
        fd, tmp_path = tempfile.mkstemp(prefix=".baseline-", suffix=".tmp", dir=str(path.parent))
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        _reject_if_symlink(path, "baseline output")
        os.replace(tmp_path, path)
        tmp_path = None
    except OSError as exc:
        raise ValueError(f"failed to write baseline '{path}': {exc}") from exc
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _evaluate_ratchet(
    baseline_path: Path,
    baseline: dict[str, int],
    current_hard_map: dict[str, int],
    git_diff_only: bool,
) -> dict[str, Any]:
    new_violations: list[dict[str, Any]] = []
    ratchet_violations: list[dict[str, Any]] = []
    grandfathered: list[dict[str, Any]] = []

    for rel in sorted(current_hard_map.keys()):
        current_lines = current_hard_map[rel]
        if rel not in baseline:
            new_violations.append(
                {
                    "path": rel,
                    "current_lines": current_lines,
                    "status": "new_violation",
                }
            )
        else:
            baseline_lines = baseline[rel]
            delta = current_lines - baseline_lines
            entry = {
                "path": rel,
                "baseline_lines": baseline_lines,
                "current_lines": current_lines,
                "delta": delta,
            }
            if current_lines > baseline_lines:
                entry["status"] = "ratchet_violation"
                ratchet_violations.append(entry)
            else:
                entry["status"] = "grandfathered"
                grandfathered.append(entry)

    resolved: list[str] = []
    if not git_diff_only:
        resolved = sorted(rel for rel in baseline.keys() if rel not in current_hard_map)

    failed_count = len(new_violations) + len(ratchet_violations)
    return {
        "baseline_path": str(baseline_path),
        "enabled": True,
        "new_violations": new_violations,
        "ratchet_violations": ratchet_violations,
        "grandfathered": grandfathered,
        "resolved": resolved,
        "failed_count": failed_count,
        "ok": failed_count == 0,
    }


def _collect_git_diff_files(
    root_resolved: Path,
    ext_set: set[str],
    ignore_dirs: set[str],
) -> list[Path]:
    try:
        top_proc = subprocess.run(
            ["git", "-C", str(root_resolved), "rev-parse", "--show-toplevel"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"failed to run git in '{root_resolved}': {exc}") from exc
    if top_proc.returncode != 0:
        raise ValueError(f"not a git repository: {root_resolved}")
    repo_root = Path(top_proc.stdout.strip()).resolve()

    try:
        status_proc = subprocess.run(
            ["git", "-C", str(repo_root), "status", "--porcelain=v1", "-z", "-uall"],
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        raise ValueError(f"failed to inspect git status in '{repo_root}': {exc}") from exc
    if status_proc.returncode != 0:
        raise ValueError(f"git status failed in '{repo_root}': {status_proc.stderr.strip()}")

    tokens = status_proc.stdout.split("\0")
    candidates: set[Path] = set()
    i = 0
    while i < len(tokens):
        entry = tokens[i]
        i += 1
        if len(entry) < 4:
            continue
        status_xy = entry[:2]
        rel_str = entry[3:]
        if "R" in status_xy or "C" in status_xy:
            if i < len(tokens):
                # Porcelain -z emits new_path first in entry, followed by old_path.
                i += 1
        if "D" in status_xy[1]:
            continue
        raw_path = repo_root / rel_str
        fpath = raw_path.resolve(strict=False)
        try:
            rel_to_root = fpath.relative_to(root_resolved)
            rel_raw = raw_path.relative_to(root_resolved)
        except ValueError:
            continue
        if any(part in ignore_dirs for part in rel_to_root.parts[:-1]):
            continue
        if any(part in ignore_dirs for part in rel_raw.parts[:-1]):
            continue
        if fpath.suffix.lower() not in ext_set:
            continue
        if raw_path.is_symlink() or not raw_path.is_file():
            continue
        cur = root_resolved
        has_symlink_component = False
        for part in rel_raw.parts:
            cur = cur / part
            try:
                if stat.S_ISLNK(os.lstat(cur).st_mode):
                    has_symlink_component = True
                    break
            except OSError:
                has_symlink_component = True
                break
        if has_symlink_component:
            continue
        candidates.add(fpath)
    return sorted(candidates, key=lambda p: p.relative_to(root_resolved).as_posix() if p.is_relative_to(root_resolved) else p.as_posix())


def _iter_target_files(
    root_resolved: Path,
    ext_set: set[str],
    ignore_dirs: set[str],
    git_diff_only: bool,
) -> list[Path]:
    if git_diff_only:
        return _collect_git_diff_files(root_resolved, ext_set, ignore_dirs)
    files: list[Path] = []
    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore_dirs)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in ext_set:
                continue
            if not fpath.is_file() or fpath.is_symlink():
                continue
            files.append(fpath)
    return files


def scan_repository(
    root: Path,
    extensions: tuple[str, ...],
    ignore_dirs: set[str],
    max_file_lines: int,
    hard_file_lines: int,
    max_fn_lines: int,
    max_inline_script_lines: int = DEFAULT_MAX_INLINE_SCRIPT_LINES,
    max_inline_style_lines: int = DEFAULT_MAX_INLINE_STYLE_LINES,
    git_diff_only: bool = False,
) -> dict[str, Any]:
    files_scanned = 0
    oversized_files: list[dict[str, Any]] = []
    oversized_functions: list[dict[str, Any]] = []
    mixed_concern_files: list[dict[str, Any]] = []
    inline_blocks: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []

    ext_set = {e if e.startswith(".") else f".{e}" for e in extensions}
    root_resolved = root.resolve()
    target_files = _iter_target_files(root_resolved, ext_set, ignore_dirs, git_diff_only)

    for fpath in target_files:
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        files_scanned += 1
        rel = fpath.relative_to(root_resolved).as_posix()
        lines = text.splitlines()
        line_count = len(lines)
        ext = fpath.suffix.lower()

        inline_info: dict[str, Any] | None = None
        inline_flags: list[str] = []
        mixed_inline_monolith = False
        if ext == ".html":
            inline_info = _extract_html_inline_blocks(text)
            scr_lines = inline_info["inline_script_lines"]
            sty_lines = inline_info["inline_style_lines"]
            if scr_lines > max_inline_script_lines:
                inline_flags.append("oversized_inline_script")
            if sty_lines > max_inline_style_lines:
                inline_flags.append("oversized_inline_style")
            if scr_lines > 0 and sty_lines > 0 and (
                line_count > max_file_lines
                or scr_lines > max_inline_script_lines
                or sty_lines > max_inline_style_lines
            ):
                mixed_inline_monolith = True
                inline_flags.append("mixed_html_css_js_monolith")
            if scr_lines > 0 or sty_lines > 0:
                inline_blocks.append(
                    {
                        "path": rel,
                        "line_count": line_count,
                        "inline_script_lines": scr_lines,
                        "inline_style_lines": sty_lines,
                        "script_block_count": inline_info["script_block_count"],
                        "style_block_count": inline_info["style_block_count"],
                        "mixed_inline_monolith": mixed_inline_monolith,
                        "flags": inline_flags,
                    }
                )

        file_severity: str | None = None
        if line_count > hard_file_lines:
            file_severity = "hard"
        elif line_count > max_file_lines:
            file_severity = "soft"

        if file_severity is not None:
            ov_entry: dict[str, Any] = {
                "path": rel,
                "line_count": line_count,
                "severity": file_severity,
                "threshold": hard_file_lines if file_severity == "hard" else max_file_lines,
            }
            if inline_info is not None:
                ov_entry["inline_script_lines"] = inline_info["inline_script_lines"]
                ov_entry["inline_style_lines"] = inline_info["inline_style_lines"]
            oversized_files.append(ov_entry)

        if ext == ".py":
            fn_issues = _scan_python_functions(text, max_fn_lines)
        elif ext == ".html" and inline_info is not None:
            fn_issues = _scan_html_functions(inline_info["script_blocks"], max_fn_lines)
        else:
            fn_issues = _scan_brace_functions(lines, ext, max_fn_lines)
        for fn in fn_issues:
            oversized_functions.append({"path": rel, **fn})

        layers = _detect_layers(lines, ext)
        mixed = _is_mixed_concerns(layers)
        if mixed:
            mixed_concern_files.append(
                {
                    "path": rel,
                    "layers": sorted(layers.keys()),
                    "import_lines": {k: sorted(v) for k, v in sorted(layers.items())},
                }
            )

        if file_severity is not None or fn_issues or mixed or inline_flags:
            actions = _build_split_recommendations(
                line_count=line_count,
                max_file_lines=max_file_lines,
                hard_file_lines=hard_file_lines,
                oversized_fns=fn_issues,
                layers=layers,
                mixed=mixed,
                inline_flags=inline_flags,
            )
            priority = (
                "hard"
                if file_severity == "hard"
                else ("medium" if mixed or mixed_inline_monolith or len(fn_issues) >= 2 else "soft")
            )
            rec_entry: dict[str, Any] = {
                "path": rel,
                "priority": priority,
                "line_count": line_count,
                "oversized_function_count": len(fn_issues),
                "mixed_layers": sorted(layers.keys()) if mixed else [],
                "actions": actions,
            }
            if inline_info is not None and inline_flags:
                rec_entry["inline_script_lines"] = inline_info["inline_script_lines"]
                rec_entry["inline_style_lines"] = inline_info["inline_style_lines"]
            recommendations.append(rec_entry)

    severity_rank = {"hard": 0, "medium": 1, "soft": 2}
    oversized_files.sort(key=lambda x: (severity_rank[x["severity"]], -x["line_count"], x["path"]))
    oversized_functions.sort(key=lambda x: (-x["line_count"], x["path"], x["start_line"]))
    mixed_concern_files.sort(key=lambda x: (-len(x["layers"]), x["path"]))
    inline_blocks.sort(key=lambda x: (-(x["inline_script_lines"] + x["inline_style_lines"]), x["path"]))
    recommendations.sort(key=lambda x: (severity_rank[x["priority"]], -x["line_count"], x["path"]))

    hard_count = sum(1 for item in oversized_files if item["severity"] == "hard")
    soft_count = sum(1 for item in oversized_files if item["severity"] == "soft")
    inline_monolith_count = sum(1 for item in inline_blocks if item["flags"])

    report: dict[str, Any] = {
        "tool": "code-bloat-scan",
        "version": VERSION,
        "root": str(root_resolved),
        "thresholds": {
            "max_file_lines": max_file_lines,
            "hard_file_lines": hard_file_lines,
            "max_fn_lines": max_fn_lines,
            "max_inline_script_lines": max_inline_script_lines,
            "max_inline_style_lines": max_inline_style_lines,
        },
        "files_scanned": files_scanned,
        "summary": {
            "hard_files": hard_count,
            "soft_files": soft_count,
            "oversized_functions": len(oversized_functions),
            "mixed_concern_files": len(mixed_concern_files),
            "inline_monolith_files": inline_monolith_count,
            "recommendations": len(recommendations),
        },
        "oversized_files": oversized_files,
        "oversized_functions": oversized_functions,
        "mixed_concern_files": mixed_concern_files,
        "inline_blocks": inline_blocks,
        "recommendations": recommendations,
        "ok": hard_count == 0,
    }
    if git_diff_only:
        report["git_diff_only"] = True
    return report


def _emit_error(msg: str, as_json: bool) -> int:
    if as_json:
        print(json.dumps({"tool": "code-bloat-scan", "ok": False, "error": msg}))
    else:
        print(f"error: {msg}", file=sys.stderr)
    return 1


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Scan source trees for oversized files, oversized functions, and mixed "
            "UI/IO/DB/network imports, emitting deterministic JSON split recommendations."
        )
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Root directory to scan (default: current directory).",
    )
    parser.add_argument(
        "--max-file-lines",
        type=int,
        default=400,
        help="Soft threshold for file line count (default: 400).",
    )
    parser.add_argument(
        "--hard-file-lines",
        type=int,
        default=1500,
        help="Hard threshold for file line count (default: 1500).",
    )
    parser.add_argument(
        "--max-fn-lines",
        type=int,
        default=80,
        help="Threshold for function line count (default: 80).",
    )
    parser.add_argument(
        "--max-inline-script-lines",
        type=int,
        default=DEFAULT_MAX_INLINE_SCRIPT_LINES,
        help="Threshold for HTML inline <script> line count (default: 150).",
    )
    parser.add_argument(
        "--max-inline-style-lines",
        type=int,
        default=DEFAULT_MAX_INLINE_STYLE_LINES,
        help="Threshold for HTML inline <style> line count (default: 150).",
    )
    parser.add_argument(
        "--baseline",
        help="Compare hard oversized files against a ratchet baseline JSON ({path: lines}).",
    )
    parser.add_argument(
        "--write-baseline",
        help="Write a deterministic JSON baseline ({path: lines}) for files over --hard-file-lines.",
    )
    parser.add_argument(
        "--git-diff-only",
        action="store_true",
        help="Scan only git-modified, staged, and untracked files under --root.",
    )
    parser.add_argument(
        "--extensions",
        default=",".join(DEFAULT_EXTENSIONS),
        help="Comma-separated file extensions to include.",
    )
    parser.add_argument(
        "--ignore-dir",
        action="append",
        default=[],
        help="Additional directory name to ignore (repeatable).",
    )
    parser.add_argument(
        "--fail-on-hard",
        action="store_true",
        help="Exit non-zero (2) on hard file violations (or ratchet violations with --baseline).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.baseline and args.write_baseline:
        return _emit_error("--baseline and --write-baseline are mutually exclusive", args.json)
    if args.write_baseline and args.git_diff_only:
        return _emit_error("--write-baseline cannot be combined with --git-diff-only", args.json)

    if "\x00" in args.root:
        return _emit_error("root path must not contain null bytes", args.json)
    root = Path(args.root)
    try:
        root_st = os.lstat(root)
    except FileNotFoundError:
        return _emit_error(f"root directory not found: {root}", args.json)
    except OSError as exc:
        return _emit_error(f"cannot inspect root directory '{root}': {exc}", args.json)
    if stat.S_ISLNK(root_st.st_mode):
        return _emit_error(f"root directory must not be a symlink: {root}", args.json)
    if not stat.S_ISDIR(root_st.st_mode):
        return _emit_error(f"root path is not a directory: {root}", args.json)

    baseline_data: dict[str, int] | None = None
    baseline_path: Path | None = None
    if args.baseline:
        baseline_path = Path(args.baseline)
        try:
            baseline_data = _load_baseline(baseline_path)
        except ValueError as exc:
            return _emit_error(str(exc), args.json)

    exts = tuple(e.strip() for e in args.extensions.split(",") if e.strip())
    ignore_dirs = set(DEFAULT_IGNORE_DIRS) | set(args.ignore_dir)
    try:
        report = scan_repository(
            root=root,
            extensions=exts,
            ignore_dirs=ignore_dirs,
            max_file_lines=max(1, args.max_file_lines),
            hard_file_lines=max(1, args.hard_file_lines),
            max_fn_lines=max(1, args.max_fn_lines),
            max_inline_script_lines=max(1, args.max_inline_script_lines),
            max_inline_style_lines=max(1, args.max_inline_style_lines),
            git_diff_only=args.git_diff_only,
        )
    except ValueError as exc:
        return _emit_error(str(exc), args.json)

    current_hard_map = {
        item["path"]: item["line_count"]
        for item in report["oversized_files"]
        if item["severity"] == "hard"
    }

    if args.write_baseline:
        out_path = Path(args.write_baseline)
        try:
            _write_baseline(out_path, current_hard_map)
        except ValueError as exc:
            return _emit_error(str(exc), args.json)
        report["baseline_written"] = {"path": str(out_path), "entries": len(current_hard_map)}

    if baseline_data is not None and baseline_path is not None:
        ratchet = _evaluate_ratchet(baseline_path, baseline_data, current_hard_map, args.git_diff_only)
        report["ratchet"] = ratchet
        report["summary"]["ratchet_new_violations"] = len(ratchet["new_violations"])
        report["summary"]["ratchet_grown_violations"] = len(ratchet["ratchet_violations"])
        report["summary"]["ratchet_grandfathered"] = len(ratchet["grandfathered"])
        report["ok"] = ratchet["ok"]

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        s = report["summary"]
        print(
            f"code-bloat-scan: {report['files_scanned']} files scanned | "
            f"hard={s['hard_files']} soft={s['soft_files']} "
            f"fns={s['oversized_functions']} mixed={s['mixed_concern_files']} "
            f"inline={s['inline_monolith_files']}"
        )
        if "ratchet" in report:
            r = report["ratchet"]
            print(
                f"  ratchet: new={len(r['new_violations'])} "
                f"grown={len(r['ratchet_violations'])} "
                f"grandfathered={len(r['grandfathered'])}"
            )
        for rec in report["recommendations"]:
            print(
                f"  [{rec['priority']}] {rec['path']} ({rec['line_count']}L) -> "
                f"{', '.join(rec['actions'])}"
            )

    if args.fail_on_hard:
        if "ratchet" in report:
            if report["ratchet"]["failed_count"] > 0:
                return 2
        elif report["summary"]["hard_files"] > 0:
            return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
