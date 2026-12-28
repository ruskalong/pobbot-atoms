#!/usr/bin/env python3
"""Language-agnostic code bloat and mixed-concern scanner (Python 3 stdlib only)."""

from __future__ import annotations

import argparse
import ast
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

DEFAULT_EXTENSIONS = (
    ".rs",
    ".swift",
    ".ts",
    ".tsx",
    ".js",
    ".py",
    ".go",
    ".c",
    ".h",
    ".kt",
    ".java",
)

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
        re.compile(r"^\s*(?:public|private|protected|static|async|\s)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*(?::[^{;]+)?\{"),
    ],
    ".tsx": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*(?::[^=]+)?=>"),
        re.compile(r"^\s*(?:public|private|protected|static|async|\s)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*(?::[^{;]+)?\{"),
    ],
    ".js": [
        re.compile(r"\bfunction\s+([A-Za-z_$][A-Za-z0-9_$]*)"),
        re.compile(r"\b(?:export\s+)?(?:const|let|var)\s+([A-Za-z_$][A-Za-z0-9_$]*)\s*=\s*(?:async\s*)?\([^)]*\)\s*=>"),
        re.compile(r"^\s*(?:static|async|\s)*([A-Za-z_$][A-Za-z0-9_$]*)\s*\([^;]*\)\s*\{"),
    ],
    ".java": [
        re.compile(r"^\s*(?:public|private|protected|static|final|synchronized|abstract|\s)+[\w<>\[\]]+\s+([A-Za-z_][A-Za-z0-9_]*)\s*\([^;]*\)\s*(?:throws\s+[\w,\s]+)?\{"),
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


def _build_split_recommendations(
    line_count: int,
    max_file_lines: int,
    hard_file_lines: int,
    oversized_fns: list[dict[str, Any]],
    layers: dict[str, list[int]],
    mixed: bool,
) -> list[str]:
    recs: list[str] = []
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


def scan_repository(
    root: Path,
    extensions: tuple[str, ...],
    ignore_dirs: set[str],
    max_file_lines: int,
    hard_file_lines: int,
    max_fn_lines: int,
) -> dict[str, Any]:
    files_scanned = 0
    oversized_files: list[dict[str, Any]] = []
    oversized_functions: list[dict[str, Any]] = []
    mixed_concern_files: list[dict[str, Any]] = []
    recommendations: list[dict[str, Any]] = []

    ext_set = {e if e.startswith(".") else f".{e}" for e in extensions}
    root_resolved = root.resolve()

    for dirpath, dirnames, filenames in os.walk(root_resolved):
        dirnames[:] = sorted(d for d in dirnames if d not in ignore_dirs)
        for fname in sorted(filenames):
            fpath = Path(dirpath) / fname
            if fpath.suffix.lower() not in ext_set:
                continue
            if not fpath.is_file() or fpath.is_symlink():
                continue
            try:
                text = fpath.read_text(encoding="utf-8", errors="ignore")
            except OSError:
                continue
            files_scanned += 1
            rel = fpath.relative_to(root_resolved).as_posix()
            lines = text.splitlines()
            line_count = len(lines)
            ext = fpath.suffix.lower()

            file_severity: str | None = None
            if line_count > hard_file_lines:
                file_severity = "hard"
            elif line_count > max_file_lines:
                file_severity = "soft"

            if file_severity is not None:
                oversized_files.append(
                    {
                        "path": rel,
                        "line_count": line_count,
                        "severity": file_severity,
                        "threshold": hard_file_lines if file_severity == "hard" else max_file_lines,
                    }
                )

            if ext == ".py":
                fn_issues = _scan_python_functions(text, max_fn_lines)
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

            if file_severity is not None or fn_issues or mixed:
                actions = _build_split_recommendations(
                    line_count=line_count,
                    max_file_lines=max_file_lines,
                    hard_file_lines=hard_file_lines,
                    oversized_fns=fn_issues,
                    layers=layers,
                    mixed=mixed,
                )
                priority = (
                    "hard"
                    if file_severity == "hard"
                    else ("medium" if mixed or len(fn_issues) >= 2 else "soft")
                )
                recommendations.append(
                    {
                        "path": rel,
                        "priority": priority,
                        "line_count": line_count,
                        "oversized_function_count": len(fn_issues),
                        "mixed_layers": sorted(layers.keys()) if mixed else [],
                        "actions": actions,
                    }
                )

    severity_rank = {"hard": 0, "medium": 1, "soft": 2}
    oversized_files.sort(key=lambda x: (severity_rank[x["severity"]], -x["line_count"], x["path"]))
    oversized_functions.sort(key=lambda x: (-x["line_count"], x["path"], x["start_line"]))
    mixed_concern_files.sort(key=lambda x: (-len(x["layers"]), x["path"]))
    recommendations.sort(key=lambda x: (severity_rank[x["priority"]], -x["line_count"], x["path"]))

    hard_count = sum(1 for item in oversized_files if item["severity"] == "hard")
    soft_count = sum(1 for item in oversized_files if item["severity"] == "soft")

    return {
        "tool": "code-bloat-scan",
        "version": VERSION,
        "root": str(root_resolved),
        "thresholds": {
            "max_file_lines": max_file_lines,
            "hard_file_lines": hard_file_lines,
            "max_fn_lines": max_fn_lines,
        },
        "files_scanned": files_scanned,
        "summary": {
            "hard_files": hard_count,
            "soft_files": soft_count,
            "oversized_functions": len(oversized_functions),
            "mixed_concern_files": len(mixed_concern_files),
            "recommendations": len(recommendations),
        },
        "oversized_files": oversized_files,
        "oversized_functions": oversized_functions,
        "mixed_concern_files": mixed_concern_files,
        "recommendations": recommendations,
        "ok": hard_count == 0,
    }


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
        help="Exit non-zero (2) if any file exceeds --hard-file-lines.",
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
    root = Path(args.root)
    if not root.is_dir():
        msg = f"root directory not found: {root}"
        if args.json:
            print(json.dumps({"tool": "code-bloat-scan", "ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1

    exts = tuple(e.strip() for e in args.extensions.split(",") if e.strip())
    ignore_dirs = set(DEFAULT_IGNORE_DIRS) | set(args.ignore_dir)
    report = scan_repository(
        root=root,
        extensions=exts,
        ignore_dirs=ignore_dirs,
        max_file_lines=max(1, args.max_file_lines),
        hard_file_lines=max(1, args.hard_file_lines),
        max_fn_lines=max(1, args.max_fn_lines),
    )

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        s = report["summary"]
        print(
            f"code-bloat-scan: {report['files_scanned']} files scanned | "
            f"hard={s['hard_files']} soft={s['soft_files']} "
            f"fns={s['oversized_functions']} mixed={s['mixed_concern_files']}"
        )
        for rec in report["recommendations"]:
            print(
                f"  [{rec['priority']}] {rec['path']} ({rec['line_count']}L) -> "
                f"{', '.join(rec['actions'])}"
            )

    if args.fail_on_hard and report["summary"]["hard_files"] > 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
