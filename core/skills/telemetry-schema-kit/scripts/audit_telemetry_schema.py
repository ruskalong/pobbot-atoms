#!/usr/bin/env python3
"""Read-only telemetry schema validator and source parity auditor with --json output."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MiB hard cap
MAX_META_BYTES_LIMIT = 4096
MAX_PREVIEW_LEN = 180

VALID_PRODUCT_ROLES = frozenset({"traffic_magnet", "activation", "cash_conversion", "retention"})
VALID_HORIZONS = frozenset({"short", "mid", "long"})
VALID_INTENTS = frozenset({"preference", "behavior", "journey", "conversion"})

EVENT_NAME_RE = re.compile(r"^[a-z][a-z0-9_.-]{1,63}$")
RATE_CAP_STR_RE = re.compile(r"^[1-9]\d*/(sec|s|min|m|hour|hr|h|day|d|session|page)$", re.IGNORECASE)

VANITY_TRIGGER_EXACT = frozenset(
    {
        "",
        "-",
        "...",
        "tbd",
        "todo",
        "fixme",
        "n/a",
        "na",
        "none",
        "null",
        "placeholder",
        "pending",
        "unknown",
        "vanity",
        "track everything",
        "just in case",
        "nice to have",
        "for reference",
        "dashboard only",
    }
)
VANITY_TRIGGER_SUBSTRINGS = (
    "tbd",
    "todo",
    "fixme",
    "placeholder",
    "just in case",
    "track everything",
    "nice to have",
    "for reference only",
    "dashboard only",
)

BANNED_PII_EXACT = frozenset(
    {
        "email",
        "e_mail",
        "ip",
        "phone",
        "name",
        "address",
        "token",
        "password",
        "passwd",
        "transcript",
        "cookie",
        "device_id",
        "deviceid",
        "imei",
        "ssn",
    }
)
BANNED_PII_TOKENS = frozenset(
    {
        "email",
        "ip",
        "phone",
        "address",
        "token",
        "password",
        "passwd",
        "transcript",
        "cookie",
        "imei",
        "ssn",
        "deviceid",
    }
)
BANNED_PII_COMPOUND_NAMES = frozenset(
    {
        "username",
        "fullname",
        "firstname",
        "lastname",
        "displayname",
        "realname",
        "legalname",
        "customername",
        "accountname",
        "authorname",
        "user_name",
        "full_name",
        "first_name",
        "last_name",
        "display_name",
        "real_name",
        "legal_name",
        "customer_name",
        "account_name",
        "author_name",
    }
)

SCANNED_EXTENSIONS = frozenset({".js", ".ts", ".tsx", ".mjs"})
IGNORED_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        "dist",
        "build",
        ".next",
        "coverage",
        "__pycache__",
        ".venv",
        "out",
    }
)

SECRET_PATTERNS = (
    re.compile(r"Bearer\s+[A-Za-z0-9._~+/=-]+", re.IGNORECASE),
    re.compile(r"sk-[A-Za-z0-9_-]{12,}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{12,}"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"AIza[0-9A-Za-z_-]{16,}"),
    re.compile(r"xox[bpars]-[A-Za-z0-9-]{10,}"),
    re.compile(r"-----BEGIN [A-Z0-9 ]+-----"),
    re.compile(
        r"(?i)\b(password|passwd|secret|api[_-]?key|access[_-]?token|auth[_-]?token|authorization)\b"
        r"(\s*[:=]\s*[\"']?)([^\"'\s,;]{4,})"
    ),
)

TRACK_CALL_RE = re.compile(r"\b(?:trackEvent|trackItemClick)\s*\(([^;]{0,300}?)\)")
FIRST_STR_RE = re.compile(r"^\s*([\"'])([a-z][a-z0-9_.-]{1,63})\1")
SECOND_STR_RE = re.compile(r"^\s*[^,\"'`()]+\s*,\s*([\"'])([a-z][a-z0-9_.-]{1,63})\1")
OBJ_EVENT_RE = re.compile(r"\b(?:event_type|event)\s*:\s*([\"'])([a-z][a-z0-9_.-]{1,63})\1")
DATA_TRACK_RE = re.compile(r"data-track\s*=\s*(?:\{\s*)?([\"'])([a-z][a-z0-9_.-]{1,63})\1(?:\s*\})?")
SHORT_E_RE = re.compile(r"(?:^|[{,\s])e\s*:\s*([\"'])([a-z][a-z0-9_.-]{1,63})\1")

COOKIE_LEAK_RE = re.compile(r"\bdocument\.cookie\b")
CREDENTIALS_INCLUDE_RE = re.compile(r"\bcredentials\s*:\s*([\"'`])include\1")

SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}


class InputError(Exception):
    """Fail-closed input, security, or I/O error (exit code 1)."""


def redact_secrets(text: str) -> str:
    """Redact common secret patterns before emitting messages or previews."""
    out = text
    for idx, pattern in enumerate(SECRET_PATTERNS):
        if idx == len(SECRET_PATTERNS) - 1:
            out = pattern.sub(r"\1\2[REDACTED]", out)
        else:
            out = pattern.sub("[REDACTED]", out)
    return out


def make_preview(line: str) -> str:
    compact = " ".join(line.strip().split())
    redacted = redact_secrets(compact)
    if len(redacted) > MAX_PREVIEW_LEN:
        return redacted[: MAX_PREVIEW_LEN - 3] + "..."
    return redacted


def check_no_traversal(raw_path: str, label: str) -> None:
    if not raw_path or "\x00" in raw_path:
        raise InputError(f"Invalid empty or NUL path for {label}.")
    parts = raw_path.replace("\\", "/").split("/")
    if ".." in parts:
        raise InputError(f"Path traversal ('..') is forbidden for {label}: {raw_path}")


def ensure_not_symlink(path: Path, label: str) -> os.stat_result:
    try:
        st = os.lstat(path)
    except OSError as exc:
        raise InputError(f"Cannot access {label} '{path}': {exc}") from exc
    if stat.S_ISLNK(st.st_mode) or os.path.islink(path):
        raise InputError(f"Symlink is forbidden for {label}: {path}")
    return st


def read_text_safe(path: Path, label: str) -> str:
    st = ensure_not_symlink(path, label)
    if not stat.S_ISREG(st.st_mode):
        raise InputError(f"Expected regular file for {label}: {path}")
    if st.st_size > MAX_FILE_BYTES:
        raise InputError(f"File exceeds {MAX_FILE_BYTES} bytes limit for {label}: {path}")
    try:
        with path.open("rb") as fh:
            raw = fh.read(MAX_FILE_BYTES + 1)
    except OSError as exc:
        raise InputError(f"Failed to read {label} '{path}': {exc}") from exc
    if len(raw) > MAX_FILE_BYTES:
        raise InputError(f"File exceeds {MAX_FILE_BYTES} bytes limit for {label}: {path}")
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise InputError(f"Non-UTF-8 content in {label} '{path}': {exc}") from exc


def load_schema(raw_path: str) -> tuple[Path, dict[str, Any]]:
    check_no_traversal(raw_path, "--schema")
    path = Path(raw_path)
    text = read_text_safe(path, "--schema")
    try:
        data = json.loads(text)
    except json.JSONDecodeError as exc:
        raise InputError(f"Malformed JSON in schema '{path}': {exc}") from exc
    if not isinstance(data, dict):
        raise InputError("Schema root must be a JSON object.")
    return path, data


def is_pii_meta_key(key: str) -> bool:
    normalized = key.strip().lower()
    if normalized in BANNED_PII_EXACT or normalized in BANNED_PII_COMPOUND_NAMES:
        return True
    if "device_id" in normalized:
        return True
    camel_split = re.sub(r"([a-z0-9])([A-Z])", r"\1_\2", key.strip()).lower()
    tokens = [tok for tok in re.split(r"[^a-z0-9]+", camel_split) if tok]
    if any(tok in BANNED_PII_TOKENS for tok in tokens):
        return True
    return False


def is_vanity_trigger(trigger: str) -> bool:
    compact = " ".join(trigger.strip().split()).lower()
    if compact in VANITY_TRIGGER_EXACT:
        return True
    if len(compact) < 12 or len(compact.split()) < 3:
        return True
    return any(marker in compact for marker in VANITY_TRIGGER_SUBSTRINGS)


def is_valid_rate_cap(value: Any) -> bool:
    if isinstance(value, str):
        return bool(RATE_CAP_STR_RE.match(value.strip()))
    if isinstance(value, dict):
        limit = value.get("limit")
        window = value.get("window")
        return (
            isinstance(limit, int)
            and not isinstance(limit, bool)
            and limit > 0
            and isinstance(window, str)
            and bool(window.strip())
        )
    return False


def validate_schema_doc(schema: dict[str, Any], schema_path: Path) -> dict[str, Any]:
    violations: list[dict[str, Any]] = []

    def add(severity: str, rule: str, field: str, message: str, event: str | None = None) -> None:
        violations.append(
            {
                "severity": severity,
                "rule": rule,
                "event": event,
                "field": field,
                "message": redact_secrets(message),
            }
        )

    product = schema.get("product")
    if not isinstance(product, str) or not product.strip():
        add("P1", "invalid_product", "product", "Field 'product' must be a non-empty string.")
        product = ""

    product_role = schema.get("product_role")
    if not isinstance(product_role, str) or product_role not in VALID_PRODUCT_ROLES:
        allowed = ", ".join(sorted(VALID_PRODUCT_ROLES))
        add(
            "P1",
            "invalid_product_role",
            "product_role",
            f"Field 'product_role' must be one of: {allowed}.",
        )
        product_role = str(product_role) if product_role is not None else ""

    privacy = schema.get("privacy")
    privacy_ok = True
    if not isinstance(privacy, dict):
        add("P0", "missing_privacy", "privacy", "Field 'privacy' must be an object with privacy hygiene flags.")
        privacy_ok = False
    else:
        if privacy.get("zero_cookie") is not True:
            add("P0", "privacy_zero_cookie", "privacy.zero_cookie", "'privacy.zero_cookie' must be true.")
            privacy_ok = False
        if privacy.get("internal_filter") is not True:
            add(
                "P0",
                "privacy_internal_filter",
                "privacy.internal_filter",
                "'privacy.internal_filter' must be true.",
            )
            privacy_ok = False
        if "bot_filter" in privacy and privacy.get("bot_filter") is not True:
            add("P2", "privacy_bot_filter", "privacy.bot_filter", "'privacy.bot_filter' should be true.")
            privacy_ok = False

    events = schema.get("events")
    seen_names: set[str] = set()
    events_total = 0
    if not isinstance(events, list) or len(events) == 0:
        add("P1", "empty_events", "events", "Field 'events' must be a non-empty array.")
    else:
        events_total = len(events)
        for idx, item in enumerate(events):
            prefix = f"events[{idx}]"
            if not isinstance(item, dict):
                add("P1", "invalid_event_entry", prefix, "Each event entry must be an object.")
                continue

            raw_name = item.get("name")
            ev_name = raw_name if isinstance(raw_name, str) and raw_name.strip() else None
            if not isinstance(raw_name, str) or not EVENT_NAME_RE.match(raw_name):
                add(
                    "P1",
                    "invalid_event_name",
                    f"{prefix}.name",
                    "Event 'name' must match ^[a-z][a-z0-9_.-]{1,63}$.",
                    event=ev_name,
                )
            elif raw_name in seen_names:
                add(
                    "P1",
                    "duplicate_event_name",
                    f"{prefix}.name",
                    f"Duplicate event name '{raw_name}'.",
                    event=raw_name,
                )
            else:
                seen_names.add(raw_name)

            horizon = item.get("horizon")
            if not isinstance(horizon, str) or horizon not in VALID_HORIZONS:
                add(
                    "P1",
                    "invalid_horizon",
                    f"{prefix}.horizon",
                    f"Event 'horizon' must be one of: {', '.join(sorted(VALID_HORIZONS))}.",
                    event=ev_name,
                )

            intent = item.get("intent")
            if not isinstance(intent, str) or intent not in VALID_INTENTS:
                add(
                    "P1",
                    "invalid_intent",
                    f"{prefix}.intent",
                    f"Event 'intent' must be one of: {', '.join(sorted(VALID_INTENTS))}.",
                    event=ev_name,
                )

            trigger = item.get("decision_trigger")
            if not isinstance(trigger, str) or is_vanity_trigger(trigger):
                add(
                    "P1",
                    "vanity_event_trigger",
                    f"{prefix}.decision_trigger",
                    "Vanity event rejected: 'decision_trigger' must describe a concrete actionable rule.",
                    event=ev_name,
                )

            meta_keys = item.get("allowed_meta_keys")
            if not isinstance(meta_keys, list):
                add(
                    "P1",
                    "invalid_allowed_meta_keys",
                    f"{prefix}.allowed_meta_keys",
                    "Field 'allowed_meta_keys' must be an array of strings.",
                    event=ev_name,
                )
            else:
                for k_idx, meta_key in enumerate(meta_keys):
                    if not isinstance(meta_key, str) or not meta_key.strip():
                        add(
                            "P1",
                            "invalid_allowed_meta_keys",
                            f"{prefix}.allowed_meta_keys[{k_idx}]",
                            "Each meta key must be a non-empty string.",
                            event=ev_name,
                        )
                    elif is_pii_meta_key(meta_key):
                        add(
                            "P0",
                            "pii_meta_key",
                            f"{prefix}.allowed_meta_keys[{k_idx}]",
                            f"Forbidden PII meta key '{meta_key}'.",
                            event=ev_name,
                        )

            max_meta_bytes = item.get("max_meta_bytes")
            if (
                not isinstance(max_meta_bytes, int)
                or isinstance(max_meta_bytes, bool)
                or max_meta_bytes < 1
                or max_meta_bytes > MAX_META_BYTES_LIMIT
            ):
                add(
                    "P1",
                    "invalid_max_meta_bytes",
                    f"{prefix}.max_meta_bytes",
                    f"Field 'max_meta_bytes' must be an integer between 1 and {MAX_META_BYTES_LIMIT}.",
                    event=ev_name,
                )

            rate_cap = item.get("rate_cap")
            if not is_valid_rate_cap(rate_cap):
                add(
                    "P1",
                    "invalid_rate_cap",
                    f"{prefix}.rate_cap",
                    "Field 'rate_cap' must be '<limit>/<window>' or {'limit': int, 'window': str}.",
                    event=ev_name,
                )

    violations.sort(key=lambda v: (SEVERITY_RANK.get(v["severity"], 9), v["rule"], v["field"]))
    p0_count = sum(1 for v in violations if v["severity"] == "P0")
    p1_count = sum(1 for v in violations if v["severity"] == "P1")
    p2_count = sum(1 for v in violations if v["severity"] == "P2")
    pii_count = sum(1 for v in violations if v["rule"] == "pii_meta_key")
    vanity_count = sum(1 for v in violations if v["rule"] == "vanity_event_trigger")

    return {
        "status": "pass" if not violations else "violation",
        "command": "validate-schema",
        "read_only": True,
        "mutations": 0,
        "schema_path": str(schema_path),
        "product": product,
        "product_role": product_role,
        "summary": {
            "events_total": events_total,
            "violations_count": len(violations),
            "p0_count": p0_count,
            "p1_count": p1_count,
            "p2_count": p2_count,
            "privacy_ok": privacy_ok,
            "pii_violations": pii_count,
            "vanity_violations": vanity_count,
        },
        "violations": violations,
    }


def strip_js_comments_preserve_lines(source: str) -> str:
    """Remove // and /* */ comments while preserving string literals and newlines."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_quote: str | None = None
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if in_quote is not None:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(nxt)
                i += 2
                continue
            if ch == in_quote:
                in_quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            in_quote = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and nxt == "*":
            i += 2
            while i < n and not (source[i] == "*" and (i + 1 < n and source[i + 1] == "/")):
                if source[i] == "\n":
                    out.append("\n")
                i += 1
            i += 2 if i < n else 0
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def extract_events_from_line(line: str, schema_names: set[str]) -> list[str]:
    found: list[str] = []
    for match in TRACK_CALL_RE.finditer(line):
        args_text = match.group(1)
        m1 = FIRST_STR_RE.match(args_text)
        if m1:
            found.append(m1.group(2))
            continue
        m2 = SECOND_STR_RE.match(args_text)
        if m2:
            found.append(m2.group(2))
            continue
        obj_m = OBJ_EVENT_RE.search(args_text)
        if obj_m:
            found.append(obj_m.group(2))
            continue
        e_m = SHORT_E_RE.search(args_text)
        if e_m:
            found.append(e_m.group(2))

    for match in DATA_TRACK_RE.finditer(line):
        found.append(match.group(2))

    for match in OBJ_EVENT_RE.finditer(line):
        found.append(match.group(2))

    for match in SHORT_E_RE.finditer(line):
        val = match.group(2)
        if val in schema_names or any(sep in val for sep in ("_", "-", ".")):
            found.append(val)

    return list(dict.fromkeys(found))


def collect_source_files(src_dir: Path) -> list[Path]:
    st = ensure_not_symlink(src_dir, "--src")
    if not stat.S_ISDIR(st.st_mode):
        raise InputError(f"Expected directory for --src: {src_dir}")

    collected: list[Path] = []
    for root, dirs, files in os.walk(src_dir, followlinks=False):
        root_path = Path(root)
        kept_dirs: list[str] = []
        for d in sorted(dirs):
            if d in IGNORED_DIRS:
                continue
            d_path = root_path / d
            ensure_not_symlink(d_path, "source directory")
            kept_dirs.append(d)
        dirs[:] = kept_dirs

        for f in sorted(files):
            f_path = root_path / f
            if f_path.suffix.lower() not in SCANNED_EXTENSIONS:
                if os.path.islink(f_path):
                    raise InputError(f"Symlink is forbidden inside --src: {f_path}")
                continue
            ensure_not_symlink(f_path, "source file")
            collected.append(f_path)
    return collected


def check_parity(schema: dict[str, Any], schema_path: Path, raw_src: str) -> dict[str, Any]:
    check_no_traversal(raw_src, "--src")
    src_dir = Path(raw_src)
    files = collect_source_files(src_dir)

    raw_events = schema.get("events")
    schema_names: list[str] = []
    if isinstance(raw_events, list):
        for entry in raw_events:
            if isinstance(entry, dict) and isinstance(entry.get("name"), str) and entry["name"].strip():
                if entry["name"] not in schema_names:
                    schema_names.append(entry["name"])
    schema_set = set(schema_names)

    emitted_locations: dict[str, list[str]] = {}
    violations: list[dict[str, Any]] = []
    cookie_leaks = 0
    creds_leaks = 0

    for f_path in files:
        rel = f_path.relative_to(src_dir).as_posix()
        content = read_text_safe(f_path, f"source file '{rel}'")
        cleaned = strip_js_comments_preserve_lines(content)
        orig_lines = content.splitlines()
        clean_lines = cleaned.splitlines()

        for line_no, clean_line in enumerate(clean_lines, start=1):
            orig_line = orig_lines[line_no - 1] if line_no - 1 < len(orig_lines) else clean_line
            preview = make_preview(orig_line)
            loc = f"{rel}:{line_no}"

            for event_name in extract_events_from_line(clean_line, schema_set):
                emitted_locations.setdefault(event_name, []).append(loc)

            if COOKIE_LEAK_RE.search(clean_line):
                cookie_leaks += 1
                violations.append(
                    {
                        "severity": "P0",
                        "rule": "cookie_leak",
                        "event": None,
                        "file": rel,
                        "line": line_no,
                        "location": loc,
                        "message": "Forbidden 'document.cookie' access detected in telemetry scope.",
                        "preview": preview,
                    }
                )

            if CREDENTIALS_INCLUDE_RE.search(clean_line):
                creds_leaks += 1
                violations.append(
                    {
                        "severity": "P0",
                        "rule": "credentials_include_leak",
                        "event": None,
                        "file": rel,
                        "line": line_no,
                        "location": loc,
                        "message": "Forbidden \"credentials: 'include'\" detected in telemetry scope.",
                        "preview": preview,
                    }
                )

    rogue_events = sorted(name for name in emitted_locations if name not in schema_set)
    unimplemented_events = sorted(name for name in schema_names if name not in emitted_locations)

    for rogue in rogue_events:
        first_loc = emitted_locations[rogue][0]
        rel, line_str = first_loc.rsplit(":", 1)
        violations.append(
            {
                "severity": "P1",
                "rule": "rogue_event",
                "event": rogue,
                "file": rel,
                "line": int(line_str),
                "location": first_loc,
                "message": f"Undocumented rogue event '{rogue}' emitted in code but missing from schema.",
                "preview": "",
            }
        )

    for missing in unimplemented_events:
        violations.append(
            {
                "severity": "P1",
                "rule": "unimplemented_event",
                "event": missing,
                "file": str(schema_path),
                "line": 0,
                "location": f"{schema_path}:0",
                "message": f"Unimplemented spec event '{missing}' declared in schema but not emitted in code.",
                "preview": "",
            }
        )

    violations.sort(key=lambda v: (SEVERITY_RANK.get(v["severity"], 9), v["rule"], v["location"], v["event"] or ""))
    emitted_summary = [
        {"name": name, "count": len(locs), "locations": locs}
        for name, locs in sorted(emitted_locations.items())
    ]

    p0_count = sum(1 for v in violations if v["severity"] == "P0")
    p1_count = sum(1 for v in violations if v["severity"] == "P1")

    return {
        "status": "pass" if not violations else "violation",
        "command": "check-parity",
        "read_only": True,
        "mutations": 0,
        "schema_path": str(schema_path),
        "src_dir": str(src_dir),
        "summary": {
            "files_scanned": len(files),
            "schema_events_count": len(schema_names),
            "emitted_events_count": len(emitted_locations),
            "rogue_events_count": len(rogue_events),
            "unimplemented_events_count": len(unimplemented_events),
            "cookie_leaks_count": cookie_leaks,
            "credentials_include_leaks_count": creds_leaks,
            "violations_count": len(violations),
            "p0_count": p0_count,
            "p1_count": p1_count,
        },
        "emitted_events": emitted_summary,
        "rogue_events": rogue_events,
        "unimplemented_events": unimplemented_events,
        "violations": violations,
    }


def print_human(report: dict[str, Any]) -> None:
    status = report["status"].upper()
    cmd = report["command"]
    summary = report.get("summary", {})
    print(f"[{status}] {cmd} | violations={summary.get('violations_count', 0)}")
    for v in report.get("violations", []):
        loc = v.get("location") or v.get("field") or ""
        print(f"  - [{v['severity']}] {v['rule']} ({loc}): {v['message']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit_telemetry_schema.py",
        description=(
            "Read-only telemetry schema validator and source parity auditor. "
            "All subcommands support --json for structured output."
        ),
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report on stdout.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_val = subparsers.add_parser(
        "validate-schema",
        help="Validate telemetry schema privacy flags, enums, triggers, and PII hygiene (--json).",
    )
    p_val.add_argument("--schema", required=True, help="Path to telemetry schema JSON file.")
    p_val.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit 2 when any policy violation is detected.",
    )
    p_val.add_argument("--json", action="store_true", help="Emit structured JSON report on stdout.")

    p_par = subparsers.add_parser(
        "check-parity",
        help="Check code-to-schema event parity and cookie/credential leaks (--json).",
    )
    p_par.add_argument("--schema", required=True, help="Path to telemetry schema JSON file.")
    p_par.add_argument("--src", required=True, help="Source directory to scan (.js/.ts/.tsx/.mjs).")
    p_par.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit 2 when any parity or privacy violation is detected.",
    )
    p_par.add_argument("--json", action="store_true", help="Emit structured JSON report on stdout.")

    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    as_json = bool(getattr(args, "json", False))

    try:
        schema_path, schema = load_schema(args.schema)
        if args.command == "validate-schema":
            report = validate_schema_doc(schema, schema_path)
        else:
            report = check_parity(schema, schema_path, args.src)
    except InputError as exc:
        msg = redact_secrets(str(exc))
        if as_json:
            print(
                json.dumps(
                    {
                        "status": "fail",
                        "command": args.command,
                        "read_only": True,
                        "mutations": 0,
                        "error": msg,
                    },
                    indent=2,
                )
            )
        else:
            print(f"[FAIL] {args.command}: {msg}", file=sys.stderr)
        return 1

    if as_json:
        print(json.dumps(report, indent=2))
    else:
        print_human(report)

    if report["status"] == "violation" and args.fail_on_violation:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
