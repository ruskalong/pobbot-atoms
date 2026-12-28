#!/usr/bin/env python3
"""Preflight, classify, snapshot, and safely execute Cloudflare D1 SQL queries."""

from __future__ import annotations

import argparse
import json
import re
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_BLOCKED = 2

_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_DB_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
_SECRET_REDACT_RE = re.compile(
    r"(?:"
    r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b|"
    r"\b(?:cfut|cfat|sk|ghp|github_pat|AKIA|ASIA)[A-Za-z0-9_-]{8,}\b|"
    r"\b[0-9a-fA-F]{32,}\b"
    r")"
)
_DELETE_FROM_RE = re.compile(r"^\s*DELETE\s+(?:LOW_PRIORITY\s+|QUICK\s+|IGNORE\s+)?FROM\b", re.IGNORECASE)
_UPDATE_RE = re.compile(r"^\s*UPDATE\b", re.IGNORECASE)
_WHERE_RE = re.compile(r"\bWHERE\b", re.IGNORECASE)
_TAUTOLOGY_WHERE_RE = re.compile(
    r"\bWHERE\s+(?:1\s*=\s*1|TRUE|'1'\s*=\s*'1'|\"1\"\s*=\s*\"1\")\s*(?:;|$)",
    re.IGNORECASE,
)
_READ_PREFIXES = ("SELECT", "WITH", "EXPLAIN", "VALUES")
_WRITE_PREFIXES = ("INSERT", "REPLACE", "UPDATE", "DELETE", "CREATE", "ALTER", "VACUUM", "REINDEX", "ANALYZE", "ATTACH", "DETACH")
_DESTRUCTIVE_DROP_RE = re.compile(r"^\s*DROP\s+(?:TABLE|INDEX|VIEW|TRIGGER|DATABASE)\b", re.IGNORECASE)
_DESTRUCTIVE_TRUNCATE_RE = re.compile(r"^\s*TRUNCATE\b", re.IGNORECASE)
_DESTRUCTIVE_ALTER_DROP_RE = re.compile(r"^\s*ALTER\s+TABLE\b.*\bDROP\s+(?:COLUMN\b|\S+)", re.IGNORECASE | re.DOTALL)
_PRAGMA_WRITE_RE = re.compile(r"^\s*PRAGMA\s+[A-Za-z0-9_.]+\s*=", re.IGNORECASE)


def sanitize_text(text: str) -> str:
    """Redact potential emails, tokens, and long hex IDs from output text."""
    return _SECRET_REDACT_RE.sub("[REDACTED]", text)


def strip_sql_comments_and_literals(sql: str) -> str:
    """Replace SQL comments with spaces and string literal bodies with empty quotes."""
    out: list[str] = []
    i = 0
    n = len(sql)
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""
        # Line comment --
        if ch == "-" and nxt == "-":
            i += 2
            while i < n and sql[i] != "\n":
                i += 1
            out.append(" ")
            continue
        # Block comment /* ... */
        if ch == "/" and nxt == "*":
            i += 2
            while i + 1 < n and not (sql[i] == "*" and sql[i + 1] == "/"):
                i += 1
            i += 2
            out.append(" ")
            continue
        # Single-quoted string literal
        if ch == "'":
            out.append("''")
            i += 1
            while i < n:
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        # Double-quoted identifier (keep contents for table/column checks)
        if ch == '"':
            out.append(ch)
            i += 1
            while i < n:
                out.append(sql[i])
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        out.append(sql[i + 1])
                        i += 2
                        continue
                    i += 1
                    break
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def split_statements(cleaned_sql: str) -> list[str]:
    """Split comment- and literal-stripped SQL on semicolons."""
    parts = [part.strip() for part in cleaned_sql.split(";")]
    return [part for part in parts if part]


def classify_sql(sql: str) -> dict[str, Any]:
    """Classify SQL statements as read-only, write, or destructive."""
    cleaned = strip_sql_comments_and_literals(sql)
    statements = split_statements(cleaned)
    if not statements:
        return {
            "classification": "invalid",
            "statement_count": 0,
            "reasons": ["empty_sql"],
            "warnings": [],
        }

    overall = "read-only"
    reasons: list[str] = []
    warnings: list[str] = []

    def escalate(level: str) -> None:
        nonlocal overall
        order = {"read-only": 0, "write": 1, "destructive": 2}
        if order[level] > order[overall]:
            overall = level

    for idx, stmt in enumerate(statements, start=1):
        upper = stmt.upper()
        first_word = upper.split(None, 1)[0]

        if _DESTRUCTIVE_DROP_RE.match(stmt):
            escalate("destructive")
            reasons.append(f"stmt_{idx}: DROP statement detected")
            continue

        if _DESTRUCTIVE_TRUNCATE_RE.match(stmt):
            escalate("destructive")
            reasons.append(f"stmt_{idx}: TRUNCATE statement detected")
            continue

        if _DELETE_FROM_RE.match(stmt):
            if not _WHERE_RE.search(stmt) or _TAUTOLOGY_WHERE_RE.search(stmt):
                escalate("destructive")
                reasons.append(f"stmt_{idx}: unscoped DELETE without restrictive WHERE clause")
            else:
                escalate("write")
                reasons.append(f"stmt_{idx}: scoped DELETE statement")
            continue

        if _DESTRUCTIVE_ALTER_DROP_RE.match(stmt):
            escalate("destructive")
            reasons.append(f"stmt_{idx}: ALTER TABLE DROP detected")
            continue

        if _UPDATE_RE.match(stmt):
            escalate("write")
            if not _WHERE_RE.search(stmt) or _TAUTOLOGY_WHERE_RE.search(stmt):
                warnings.append(f"stmt_{idx}: unscoped UPDATE without restrictive WHERE clause")
            else:
                reasons.append(f"stmt_{idx}: scoped UPDATE statement")
            continue

        if first_word == "PRAGMA":
            if _PRAGMA_WRITE_RE.match(stmt):
                escalate("write")
                reasons.append(f"stmt_{idx}: mutating PRAGMA statement")
            continue

        if first_word == "WITH":
            if re.search(r"\b(INSERT|UPDATE|DELETE|REPLACE)\b", upper):
                escalate("write")
                reasons.append(f"stmt_{idx}: mutating CTE detected")
            continue

        if first_word in _READ_PREFIXES:
            continue

        if first_word in _WRITE_PREFIXES:
            escalate("write")
            reasons.append(f"stmt_{idx}: {first_word} write statement")
            continue

        escalate("write")
        warnings.append(f"stmt_{idx}: unrecognized leading keyword '{first_word}' treated as write")

    return {
        "classification": overall,
        "statement_count": len(statements),
        "reasons": reasons,
        "warnings": warnings,
    }


def _run_wrangler(args: list[str], timeout: int = 60) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        args,
        shell=False,
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def preflight_wrangler(wrangler_bin: str, check_auth: bool) -> dict[str, Any]:
    """Check wrangler binary availability and optional authentication status."""
    resolved = shutil.which(wrangler_bin)
    if resolved is None:
        candidate = Path(wrangler_bin)
        if candidate.is_file():
            resolved = str(candidate)

    result: dict[str, Any] = {
        "wrangler_available": resolved is not None,
        "wrangler_bin": Path(resolved).name if resolved else wrangler_bin,
        "auth_checked": False,
        "authenticated": None,
        "error": None,
    }
    if resolved is None:
        result["error"] = "wrangler executable not found in PATH"
        return result

    if not check_auth:
        return result

    result["auth_checked"] = True
    try:
        proc = _run_wrangler([resolved, "whoami"], timeout=30)
    except (OSError, subprocess.TimeoutExpired) as exc:
        result["authenticated"] = False
        result["error"] = f"wrangler whoami failed: {type(exc).__name__}"
        return result

    combined = f"{proc.stdout}\n{proc.stderr}".lower()
    if proc.returncode != 0 or "not authenticated" in combined or "not logged in" in combined:
        result["authenticated"] = False
        result["error"] = "wrangler authentication required"
    else:
        result["authenticated"] = True
    return result


def _parse_wrangler_json(stdout: str) -> list[dict[str, Any]]:
    raw = stdout.strip()
    if not raw:
        return []
    parsed = json.loads(raw)
    if isinstance(parsed, list):
        return [item for item in parsed if isinstance(item, dict)]
    if isinstance(parsed, dict):
        return [parsed]
    return []


def _extract_meta(payloads: list[dict[str, Any]]) -> dict[str, int]:
    totals = {"changes": 0, "rows_read": 0, "rows_written": 0}
    last_row_id: int | None = None
    for item in payloads:
        meta = item.get("meta")
        if not isinstance(meta, dict):
            continue
        for key in totals:
            val = meta.get(key)
            if isinstance(val, (int, float)):
                totals[key] += int(val)
        rid = meta.get("last_row_id")
        if isinstance(rid, int):
            last_row_id = rid
    summary: dict[str, Any] = dict(totals)
    if last_row_id is not None:
        summary["last_row_id"] = last_row_id
    return summary


def _query_table_count(resolved_bin: str, db: str, target_flag: str, table: str) -> int | None:
    sql = f'SELECT COUNT(*) AS cnt FROM "{table}"'
    proc = _run_wrangler([resolved_bin, "d1", "execute", db, target_flag, "--json", "--command", sql])
    if proc.returncode != 0:
        return None
    try:
        payloads = _parse_wrangler_json(proc.stdout)
    except json.JSONDecodeError:
        return None
    for item in payloads:
        rows = item.get("results")
        if isinstance(rows, list) and rows and isinstance(rows[0], dict):
            cnt = rows[0].get("cnt")
            if isinstance(cnt, int):
                return cnt
    return None


def _snapshot_table(
    resolved_bin: str,
    db: str,
    target_flag: str,
    table: str,
    snapshot_dir: str | None,
) -> dict[str, Any]:
    sql = f'SELECT * FROM "{table}"'
    proc = _run_wrangler([resolved_bin, "d1", "execute", db, target_flag, "--json", "--command", sql], timeout=120)
    if proc.returncode != 0:
        raise RuntimeError(f"snapshot failed: {sanitize_text(proc.stderr.strip() or proc.stdout.strip())}")
    payloads = _parse_wrangler_json(proc.stdout)
    rows: list[Any] = []
    for item in payloads:
        batch = item.get("results")
        if isinstance(batch, list):
            rows.extend(batch)

    if snapshot_dir:
        out_dir = Path(snapshot_dir)
        out_dir.mkdir(parents=True, exist_ok=True)
    else:
        out_dir = Path(tempfile.mkdtemp(prefix="cf-d1-snapshot-"))

    snap_path = out_dir / f"{db}-{table}-snapshot.json"
    snap_payload = {
        "database": db,
        "table": table,
        "target": target_flag.lstrip("-"),
        "row_count": len(rows),
        "rows": rows,
    }
    snap_path.write_text(json.dumps(snap_payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    return {
        "table": table,
        "path": str(snap_path),
        "row_count": len(rows),
    }


def _emit(receipt: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(receipt, indent=2, ensure_ascii=False))
        return
    status = receipt.get("status", "unknown")
    classification = receipt.get("classification", "unknown")
    print(f"status={status} db={receipt.get('db')} target={receipt.get('target')} class={classification}")
    for reason in receipt.get("reasons", []):
        print(f"  - {reason}")
    for warn in receipt.get("warnings", []):
        print(f"  ! {warn}")
    if receipt.get("snapshot"):
        snap = receipt["snapshot"]
        print(f"  snapshot={snap['path']} rows={snap['row_count']}")
    if receipt.get("row_delta") is not None:
        print(f"  row_delta={receipt['row_delta']}")
    if receipt.get("error"):
        print(f"  error={receipt['error']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="cf_d1_safe_exec.py",
        description="Preflight, classify, snapshot, and safely execute Cloudflare D1 SQL queries.",
    )
    parser.add_argument("--db", required=True, help="Cloudflare D1 database name.")
    sql_group = parser.add_mutually_exclusive_group(required=True)
    sql_group.add_argument("--sql", help="Inline SQL query string.")
    sql_group.add_argument("--sql-file", help="Path to a SQL file.")
    target_group = parser.add_mutually_exclusive_group()
    target_group.add_argument("--local", action="store_true", help="Execute against local D1 (default).")
    target_group.add_argument("--remote", action="store_true", help="Execute against remote D1.")
    parser.add_argument("--snapshot-table", help="Table name to snapshot to JSON before mutating.")
    parser.add_argument("--snapshot-dir", help="Scratch directory for pre-mutation JSON snapshots.")
    parser.add_argument("--allow-destructive", action="store_true", help="Allow DROP, TRUNCATE, or unscoped DELETE.")
    parser.add_argument("--dry-run", action="store_true", help="Validate and classify without executing SQL.")
    parser.add_argument("--wrangler-bin", default="wrangler", help="Optional path/name of wrangler binary.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    target = "remote" if args.remote else "local"
    target_flag = "--remote" if args.remote else "--local"

    if not _DB_NAME_RE.match(args.db):
        _emit(
            {"status": "error", "db": args.db, "target": target, "error": "invalid database name"},
            args.json,
        )
        return EXIT_ERROR

    if args.snapshot_table and not _IDENT_RE.match(args.snapshot_table):
        _emit(
            {"status": "error", "db": args.db, "target": target, "error": "invalid snapshot table identifier"},
            args.json,
        )
        return EXIT_ERROR

    sql_file_path: Path | None = None
    if args.sql_file:
        sql_file_path = Path(args.sql_file)
        if not sql_file_path.is_file():
            _emit(
                {"status": "error", "db": args.db, "target": target, "error": "sql-file not found"},
                args.json,
            )
            return EXIT_ERROR
        sql_text = sql_file_path.read_text(encoding="utf-8")
    else:
        sql_text = args.sql

    analysis = classify_sql(sql_text)
    classification = analysis["classification"]

    receipt: dict[str, Any] = {
        "status": "pending",
        "db": args.db,
        "target": target,
        "dry_run": bool(args.dry_run),
        "classification": classification,
        "statement_count": analysis["statement_count"],
        "reasons": analysis["reasons"],
        "warnings": analysis["warnings"],
        "preflight": None,
        "snapshot": None,
        "meta": None,
        "rows_before": None,
        "rows_after": None,
        "row_delta": None,
        "result_row_count": None,
    }

    if classification == "invalid":
        receipt["status"] = "error"
        receipt["error"] = "SQL input is empty after stripping comments"
        _emit(receipt, args.json)
        return EXIT_ERROR

    if classification == "destructive" and not args.allow_destructive:
        receipt["status"] = "blocked"
        receipt["error"] = "destructive SQL blocked; pass --allow-destructive to override"
        receipt["preflight"] = preflight_wrangler(args.wrangler_bin, check_auth=False)
        _emit(receipt, args.json)
        return EXIT_BLOCKED

    if args.dry_run:
        receipt["preflight"] = preflight_wrangler(args.wrangler_bin, check_auth=False)
        receipt["status"] = "dry-run"
        _emit(receipt, args.json)
        return EXIT_OK

    preflight = preflight_wrangler(args.wrangler_bin, check_auth=(target == "remote"))
    receipt["preflight"] = preflight
    if not preflight["wrangler_available"]:
        receipt["status"] = "error"
        receipt["error"] = preflight["error"]
        _emit(receipt, args.json)
        return EXIT_ERROR
    if target == "remote" and not preflight["authenticated"]:
        receipt["status"] = "error"
        receipt["error"] = preflight["error"]
        _emit(receipt, args.json)
        return EXIT_ERROR

    resolved_bin = shutil.which(args.wrangler_bin) or str(Path(args.wrangler_bin))

    if args.snapshot_table and classification != "read-only":
        try:
            snap = _snapshot_table(resolved_bin, args.db, target_flag, args.snapshot_table, args.snapshot_dir)
            receipt["snapshot"] = snap
            receipt["rows_before"] = snap["row_count"]
        except (OSError, RuntimeError, json.JSONDecodeError, subprocess.TimeoutExpired) as exc:
            receipt["status"] = "error"
            receipt["error"] = sanitize_text(str(exc))
            _emit(receipt, args.json)
            return EXIT_ERROR
    elif args.snapshot_table:
        receipt["rows_before"] = _query_table_count(resolved_bin, args.db, target_flag, args.snapshot_table)

    cmd = [resolved_bin, "d1", "execute", args.db, target_flag, "--json"]
    if sql_file_path is not None:
        cmd.extend(["--file", str(sql_file_path)])
    else:
        cmd.extend(["--command", sql_text])

    try:
        proc = _run_wrangler(cmd, timeout=120)
    except (OSError, subprocess.TimeoutExpired) as exc:
        receipt["status"] = "error"
        receipt["error"] = f"wrangler execute failed: {type(exc).__name__}"
        _emit(receipt, args.json)
        return EXIT_ERROR

    if proc.returncode != 0:
        receipt["status"] = "error"
        receipt["error"] = sanitize_text(proc.stderr.strip() or proc.stdout.strip() or f"exit {proc.returncode}")
        _emit(receipt, args.json)
        return EXIT_ERROR

    try:
        payloads = _parse_wrangler_json(proc.stdout)
    except json.JSONDecodeError:
        payloads = []

    receipt["meta"] = _extract_meta(payloads)
    total_rows = 0
    for item in payloads:
        res = item.get("results")
        if isinstance(res, list):
            total_rows += len(res)
    receipt["result_row_count"] = total_rows

    if args.snapshot_table and classification != "read-only":
        rows_after = _query_table_count(resolved_bin, args.db, target_flag, args.snapshot_table)
        receipt["rows_after"] = rows_after
        if rows_after is not None and receipt["rows_before"] is not None:
            receipt["row_delta"] = rows_after - receipt["rows_before"]
    elif receipt["rows_before"] is not None:
        receipt["rows_after"] = receipt["rows_before"]
        receipt["row_delta"] = 0

    receipt["status"] = "executed"
    _emit(receipt, args.json)
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
