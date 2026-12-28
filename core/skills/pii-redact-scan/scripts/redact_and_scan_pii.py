#!/usr/bin/env python3
"""Scan and redact secrets, high-entropy strings, home paths, PII, and private IPs."""

from __future__ import annotations

import argparse
import difflib
import fnmatch
import hashlib
import json
import math
import os
import re
import shutil
import sys
import tempfile
from collections import Counter
from dataclasses import dataclass
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FINDINGS = 1
EXIT_ERROR = 2

_SKIP_DIRS = frozenset({".git", "__pycache__", ".venv", "node_modules", ".pytest_cache"})
_EXAMPLE_DOMAINS = frozenset({"example.com", "example.org", "example.net"})

_PEM_KEY_RE = re.compile(
    r"-----BEGIN\s+(?:[A-Z0-9 ]+\s+)?PRIVATE\s+KEY-----"
    r"(?:[\s\S]*?-----END\s+(?:[A-Z0-9 ]+\s+)?PRIVATE\s+KEY-----)?",
    re.MULTILINE,
)

# Order matters: more specific tokens before broader ones.
_PATTERN_SPECS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "api_key_anthropic",
        "[REDACTED:ANTHROPIC_KEY]",
        re.compile(r"(?<![A-Za-z0-9_-])sk-ant-[A-Za-z0-9_-]{12,}"),
    ),
    (
        "api_key_openai",
        "[REDACTED:OPENAI_KEY]",
        re.compile(r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|svcacct-)?[A-Za-z0-9_-]{16,}"),
    ),
    (
        "api_key_github",
        "[REDACTED:GITHUB_TOKEN]",
        re.compile(r"(?<![A-Za-z0-9_-])(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})"),
    ),
    (
        "api_key_aws",
        "[REDACTED:AWS_KEY]",
        re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{16}(?![A-Za-z0-9_-])"),
    ),
    (
        "api_key_cloudflare",
        "[REDACTED:CF_TOKEN]",
        re.compile(r"(?<![A-Za-z0-9_-])(?:cfut|cfat)_[A-Za-z0-9_-]{16,}"),
    ),
    (
        "api_key_slack",
        "[REDACTED:SLACK_TOKEN]",
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}"),
    ),
    (
        "jwt_token",
        "[REDACTED:JWT]",
        re.compile(r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,}\.eyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}"),
    ),
    (
        "home_path_unix",
        "[REDACTED:HOME_PATH]",
        re.compile(r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+"),
    ),
    (
        "home_path_windows",
        "[REDACTED:HOME_PATH]",
        re.compile(r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+"),
    ),
    (
        "email",
        "[REDACTED:EMAIL]",
        re.compile(r"\b([A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,}))\b"),
    ),
    (
        "phone",
        "[REDACTED:PHONE]",
        re.compile(
            r"(?:"
            r"(?<![0-9-])\+86[\s-]?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?![0-9])|"
            r"(?<![0-9-])\+[1-9]\d{0,2}[\s.-]?\(?\d{2,4}\)?[\s.-]?\d{3,4}[\s.-]?\d{4}(?![0-9])|"
            r"(?<![A-Za-z0-9_.-])1[3-9]\d{9}(?![A-Za-z0-9_.-])|"
            r"(?<![0-9A-Za-z_])\(?[2-9]\d{2}\)?[\s.-][2-9]\d{2}[\s.-]\d{4}(?![0-9A-Za-z_])"
            r")"
        ),
    ),
    (
        "private_ip",
        "[REDACTED:PRIVATE_IP]",
        re.compile(
            r"(?<![0-9.])(?:"
            r"192\.168\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
            r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
            r"10\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
            r"172\.(?:1[6-9]|2\d|3[01])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
            r")(?![0-9.])"
        ),
    ),
)

_ENTROPY_CANDIDATE_RE = re.compile(
    r"(?<![A-Za-z0-9_/+!@#$%^&*.~-])[A-Za-z0-9_/+!@#$%^&*.~-]{24,}=*"
)
_SECRET_CONTEXT_RE = re.compile(
    r"(?:api[_-]?key|secret|token|password|passwd|auth|bearer|credential|access[_-]?key|private[_-]?key)",
    re.IGNORECASE,
)
_HEX_ONLY_RE = re.compile(r"^[0-9a-fA-F]+$")
_SAFE_UPPER_CONST_RE = re.compile(r"^[A-Z][A-Z0-9_]+$")
_SAFE_IDENT_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.]*$")


@dataclass(frozen=True)
class SpanMatch:
    start: int
    end: int
    rule: str
    replacement: str
    line: int
    column: int
    length: int
    fingerprint: str


def shannon_entropy(value: str) -> float:
    """Compute Shannon entropy (bits per character) of value."""
    if not value:
        return 0.0
    length = len(value)
    counts = Counter(value)
    return -sum((count / length) * math.log2(count / length) for count in counts.values())


def _fingerprint(secret: str) -> str:
    return hashlib.sha256(secret.encode("utf-8", errors="replace")).hexdigest()[:8]


def _char_class_count(token: str) -> int:
    classes = 0
    if any(ch.islower() for ch in token):
        classes += 1
    if any(ch.isupper() for ch in token):
        classes += 1
    if any(ch.isdigit() for ch in token):
        classes += 1
    if any(not ch.isalnum() for ch in token):
        classes += 1
    return classes


def _line_col(text: str, offset: int) -> tuple[int, int]:
    line = text.count("\n", 0, offset) + 1
    last_nl = text.rfind("\n", 0, offset)
    col = offset + 1 if last_nl == -1 else offset - last_nl
    return line, col


def _overlaps(span: tuple[int, int], existing: list[tuple[int, int]]) -> bool:
    s, e = span
    return any(s < ex_e and e > ex_s for ex_s, ex_e in existing)


def _home_path_replacement(raw: str) -> str:
    if raw.startswith("/Users/"):
        return "/Users/[REDACTED_USER]"
    if raw.startswith("/home/"):
        return "/home/[REDACTED_USER]"
    drive = raw[:2]
    sep = "\\" if "\\" in raw else "/"
    return f"{drive}{sep}Users{sep}[REDACTED_USER]"


def _is_likely_secret_entropy(
    text: str,
    start: int,
    end: int,
    token: str,
    threshold: float,
    min_len: int,
) -> bool:
    if len(token) < min_len:
        return False
    if token.startswith("REDACTED") or "[REDACTED:" in token:
        return False
    line_start = text.rfind("\n", 0, start) + 1
    prefix_context = text[line_start:start]
    has_secret_ctx = bool(_SECRET_CONTEXT_RE.search(prefix_context))
    # Ignore pure uppercase identifiers like LONG_CONFIG_ENVIRONMENT_NAME
    if _SAFE_UPPER_CONST_RE.match(token) and "_" in token:
        return False
    # Ignore pure dotted identifiers/module names without secret context.
    if "." in token and _SAFE_IDENT_RE.match(token) and not has_secret_ctx:
        return False
    # Ignore pure hex digests (e.g., git SHA) unless preceded by explicit secret context.
    if _HEX_ONLY_RE.match(token) and not has_secret_ctx:
        return False
    # Ignore long slash/path-like strings without secret context.
    if "/" in token and not has_secret_ctx and "=" not in token:
        return False

    classes = _char_class_count(token)
    entropy = shannon_entropy(token)
    if has_secret_ctx:
        return classes >= 2 and entropy >= max(3.6, threshold - 0.5)
    return classes >= 3 and entropy >= threshold


def find_matches(
    text: str,
    entropy_threshold: float = 4.5,
    min_entropy_len: int = 24,
    allow_example_domains: bool = True,
) -> list[SpanMatch]:
    """Find all non-overlapping secret and PII spans in text."""
    matches: list[SpanMatch] = []
    occupied: list[tuple[int, int]] = []

    def record(start: int, end: int, rule: str, replacement: str) -> None:
        if _overlaps((start, end), occupied):
            return
        raw = text[start:end]
        line, col = _line_col(text, start)
        matches.append(
            SpanMatch(
                start=start,
                end=end,
                rule=rule,
                replacement=replacement,
                line=line,
                column=col,
                length=len(raw),
                fingerprint=_fingerprint(raw),
            )
        )
        occupied.append((start, end))

    # 1. PEM private keys (possibly multi-line)
    for match in _PEM_KEY_RE.finditer(text):
        record(match.start(), match.end(), "pem_private_key", "[REDACTED:PEM_KEY]")

    # 2. Structured regex rules
    for rule, placeholder, pattern in _PATTERN_SPECS:
        for match in pattern.finditer(text):
            if rule == "email" and allow_example_domains:
                domain = match.group(2).lower()
                if domain in _EXAMPLE_DOMAINS:
                    continue
            rep = _home_path_replacement(match.group(0)) if rule.startswith("home_path_") else placeholder
            record(match.start(), match.end(), rule, rep)

    # 3. High-entropy secret strings
    for match in _ENTROPY_CANDIDATE_RE.finditer(text):
        token = match.group(0)
        if _is_likely_secret_entropy(text, match.start(), match.end(), token, entropy_threshold, min_entropy_len):
            record(match.start(), match.end(), "high_entropy_secret", "[REDACTED:HIGH_ENTROPY]")

    matches.sort(key=lambda m: (m.start, m.end))
    return matches


def apply_redactions(text: str, matches: list[SpanMatch], tag_mode: str = "placeholder") -> str:
    """Replace matched spans safely from right to left."""
    if not matches:
        return text
    parts: list[str] = []
    cursor = 0
    for m in matches:
        parts.append(text[cursor:m.start])
        if tag_mode == "masked":
            parts.append(f"[MASKED:{m.rule}:{m.fingerprint}:len={m.length}]")
        else:
            parts.append(m.replacement)
        cursor = m.end
    parts.append(text[cursor:])
    return "".join(parts)


def build_safe_diff(source_label: str, original: str, matches: list[SpanMatch]) -> str:
    """Build a unified diff preview that never exposes raw secret values."""
    masked_before = apply_redactions(original, matches, tag_mode="masked")
    redacted_after = apply_redactions(original, matches, tag_mode="placeholder")
    diff_lines = difflib.unified_diff(
        masked_before.splitlines(keepends=True),
        redacted_after.splitlines(keepends=True),
        fromfile=f"{source_label} (masked-original)",
        tofile=f"{source_label} (redacted)",
    )
    return "".join(diff_lines)


def _is_binary_bytes(sample: bytes) -> bool:
    return b"\x00" in sample


def _should_exclude(path: Path, root: Path, excludes: list[str]) -> bool:
    try:
        rel = str(path.relative_to(root))
    except ValueError:
        rel = path.name
    return any(fnmatch.fnmatch(path.name, pat) or fnmatch.fnmatch(rel, pat) for pat in excludes)


def _collect_files(paths: list[Path], excludes: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for target in paths:
        if target.is_file():
            resolved = target.absolute()
            if resolved not in seen and not _should_exclude(target, target.parent, excludes):
                seen.add(resolved)
                files.append(target)
        elif target.is_dir():
            for root, dirs, filenames in os.walk(target):
                dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
                root_path = Path(root)
                for fname in sorted(filenames):
                    fpath = root_path / fname
                    if _should_exclude(fpath, target, excludes):
                        continue
                    resolved = fpath.absolute()
                    if resolved not in seen:
                        seen.add(resolved)
                        files.append(fpath)
    return files


def _atomic_write_text(path: Path, content: str) -> None:
    if path.is_symlink():
        raise OSError(f"refusing atomic in-place write to symlink: {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        shutil.copymode(path, tmp_path)
        os.replace(tmp_path, path)
    except Exception:
        if tmp_path.exists():
            tmp_path.unlink()
        raise


def _findings_to_dicts(source: str, matches: list[SpanMatch]) -> list[dict[str, Any]]:
    return [
        {
            "source": source,
            "line": m.line,
            "column": m.column,
            "rule": m.rule,
            "length": m.length,
            "fingerprint": m.fingerprint,
            "replacement": m.replacement,
        }
        for m in matches
    ]


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="redact_and_scan_pii.py",
        description="Scan and redact secrets, high-entropy strings, home paths, PII, and private IPs.",
    )
    parser.add_argument("paths", nargs="*", help="Files or directories to scan/redact.")
    parser.add_argument("--path", dest="extra_paths", action="append", default=[], help="Additional file/dir path.")
    parser.add_argument("--stdin", action="store_true", help="Read input text from stdin.")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--scan", action="store_true", help="Report redacted locations only (default).")
    mode_group.add_argument("--redact", action="store_true", help="Redact findings with placeholders.")

    redact_sub = parser.add_mutually_exclusive_group()
    redact_sub.add_argument("--preview", action="store_true", help="Dry-run masked diff preview (with --redact).")
    redact_sub.add_argument("--in-place", action="store_true", help="Atomically write redacted files (with --redact).")

    parser.add_argument("--entropy-threshold", type=float, default=4.5, help="Shannon entropy threshold (default: 4.5).")
    parser.add_argument("--min-entropy-len", type=int, default=24, help="Min length for entropy scan (default: 24).")
    parser.add_argument("--exclude", action="append", default=[], help="Glob pattern to exclude (repeatable).")
    parser.add_argument("--strict-example-domains", action="store_true", help="Also flag @example.* email addresses.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    is_redact = bool(args.redact)
    if (args.preview or args.in_place) and not is_redact:
        parser.error("--preview and --in-place require --redact")
    if is_redact and not args.stdin and not (args.preview or args.in_place):
        parser.error("--redact on files requires either --preview or --in-place")

    raw_paths = [Path(p) for p in [*args.paths, *args.extra_paths]]
    if not args.stdin and not raw_paths:
        parser.error("provide at least one path or --stdin")

    all_findings: list[dict[str, Any]] = []
    diffs: dict[str, str] = {}
    modified_files: list[str] = []
    skipped_files: list[dict[str, str]] = []
    redacted_stdout_text: str | None = None
    allow_example = not args.strict_example_domains

    if args.stdin:
        text = sys.stdin.read()
        matches = find_matches(text, args.entropy_threshold, args.min_entropy_len, allow_example)
        all_findings.extend(_findings_to_dicts("<stdin>", matches))
        if is_redact:
            if args.preview:
                diffs["<stdin>"] = build_safe_diff("<stdin>", text, matches)
            else:
                redacted_stdout_text = apply_redactions(text, matches, tag_mode="placeholder")
    else:
        for p in raw_paths:
            if not p.exists():
                skipped_files.append({"source": str(p), "reason": "not_found"})
        existing_paths = [p for p in raw_paths if p.exists()]
        files = _collect_files(existing_paths, args.exclude)

        for fpath in files:
            if fpath.is_symlink() and is_redact and args.in_place:
                skipped_files.append({"source": str(fpath), "reason": "symlink_refused"})
                continue
            try:
                raw_bytes = fpath.read_bytes()
            except OSError as exc:
                skipped_files.append({"source": str(fpath), "reason": f"read_error:{type(exc).__name__}"})
                continue
            if _is_binary_bytes(raw_bytes[:8192]):
                skipped_files.append({"source": str(fpath), "reason": "binary_skipped"})
                continue
            text = raw_bytes.decode("utf-8", errors="replace")
            matches = find_matches(text, args.entropy_threshold, args.min_entropy_len, allow_example)
            if not matches:
                continue
            source_str = str(fpath)
            all_findings.extend(_findings_to_dicts(source_str, matches))
            if is_redact:
                if args.preview:
                    diffs[source_str] = build_safe_diff(source_str, text, matches)
                elif args.in_place:
                    redacted_text = apply_redactions(text, matches, tag_mode="placeholder")
                    try:
                        _atomic_write_text(fpath, redacted_text)
                        modified_files.append(source_str)
                    except OSError as exc:
                        skipped_files.append({"source": source_str, "reason": f"write_error:{type(exc).__name__}"})

    mode = "scan"
    if is_redact:
        mode = "redact-preview" if args.preview else ("redact-stdin" if args.stdin else "redact-in-place")

    rule_counts: dict[str, int] = dict(sorted(Counter(f["rule"] for f in all_findings).items()))
    has_missing = any(item["reason"] == "not_found" for item in skipped_files)
    report: dict[str, Any] = {
        "status": "findings" if (mode == "scan" and all_findings) else ("error" if has_missing else "ok"),
        "mode": mode,
        "findings_count": len(all_findings),
        "rule_counts": rule_counts,
        "modified_files": modified_files,
        "skipped_files": skipped_files,
        "findings": all_findings,
    }
    if diffs:
        report["diff_preview"] = diffs
    if redacted_stdout_text is not None:
        report["redacted_text"] = redacted_stdout_text

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    elif redacted_stdout_text is not None:
        sys.stdout.write(redacted_stdout_text)
    else:
        print(f"status={report['status']} mode={mode} findings={report['findings_count']}")
        for f in all_findings:
            print(f"  {f['source']}:{f['line']}:{f['column']} [{f['rule']}] len={f['length']} fp={f['fingerprint']}")
        for src, diff in diffs.items():
            print(diff, end="" if diff.endswith("\n") else "\n")

    if has_missing and not all_findings and mode == "scan":
        return EXIT_ERROR
    if mode == "scan" and all_findings:
        return EXIT_FINDINGS
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
