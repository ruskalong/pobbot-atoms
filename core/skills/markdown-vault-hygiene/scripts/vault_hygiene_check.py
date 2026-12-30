#!/usr/bin/env python3
"""Strictly read-only Obsidian/Markdown vault hygiene auditor with --json output.

Stdlib-only. Never mutates vault contents and never follows symlinks outside
the vault root.
"""

from __future__ import annotations

import argparse
import fnmatch
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_FAIL = 1

DEFAULT_EXCLUDE_DIRS = frozenset({".obsidian", ".trash", ".git", "_archive"})
DEFAULT_MAX_FILES = 5000
MAX_FILE_BYTES = 10 * 1024 * 1024
INDEX_ENTRY_NAMES = frozenset({"readme.md", "index.md", "home.md", "moc.md"})

_MARKDOWN_EXTS = frozenset({".md", ".markdown"})
_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z0-9_.-]+)\s*:(.*)$")
_BLOCK_SCALAR_RE = re.compile(r"^[|>][+-]?\d*$")
_FENCE_OPEN_RE = re.compile(r"^[ ]{0,3}(`{3,}|~{3,})")
_HEADING_RE = re.compile(r"^[ ]{0,3}#{1,6}[ \t]+(.*)$")
_WIKILINK_RE = re.compile(r"(!?)\[\[([^\[\]\r\n]+?)\]\]")
_HTML_COMMENT_RE = re.compile(r"<!--.*?-->", re.DOTALL)
_CONFLICT_SYNCTHING_RE = re.compile(r"\.sync-conflict-", re.IGNORECASE)
_CONFLICT_PHRASE_RE = re.compile(r"conflicted copy", re.IGNORECASE)
_CONFLICT_NUM2_RE = re.compile(r" 2\.md$", re.IGNORECASE)
_CONFLICT_NUM_RE = re.compile(r"^(.+) ([2-9]|[1-9]\d+)\.md$", re.IGNORECASE)

_SECRET_RULES: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "private_key_block",
        re.compile(r"-----BEGIN\s+(?:[A-Z0-9 ]*\s+)?PRIVATE\s+KEY-----"),
        "-----BEGIN ***REDACTED*** KEY-----",
    ),
    (
        "openai_or_anthropic_key",
        re.compile(
            r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-|svcacct-|admin-)?[A-Za-z0-9_-]{16,}"
        ),
        "sk-***REDACTED***",
    ),
    (
        "github_classic_pat",
        re.compile(r"(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{16,}"),
        "ghp_***REDACTED***",
    ),
    (
        "github_fine_grained_pat",
        re.compile(r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{16,}"),
        "github_pat_***REDACTED***",
    ),
    (
        "github_oauth_or_app_token",
        re.compile(r"(?<![A-Za-z0-9_-])gh[ousr]_[A-Za-z0-9]{16,}"),
        "gh*_***REDACTED***",
    ),
    (
        "aws_access_key_id",
        re.compile(r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{12,}(?![0-9A-Z])"),
        "AKIA***REDACTED***",
    ),
    (
        "resend_style_api_key",
        re.compile(r"(?<![A-Za-z0-9_-])re_[A-Za-z0-9]{16,}"),
        "re_***REDACTED***",
    ),
    (
        "slack_token",
        re.compile(r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{12,}"),
        "xox*-***REDACTED***",
    ),
)

_REPEATED_CHAR_RE = re.compile(r"^(.)\1{11,}$")

_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"  # Regional indicator flags
    "\U0001F300-\U0001F5FF"  # Misc Symbols and Pictographs
    "\U0001F600-\U0001F64F"  # Emoticons
    "\U0001F680-\U0001F6FF"  # Transport and Map
    "\U0001F700-\U0001F77F"  # Alchemical Symbols
    "\U0001F780-\U0001F7FF"  # Geometric Shapes Extended
    "\U0001F800-\U0001F8FF"  # Supplemental Arrows-C
    "\U0001F900-\U0001F9FF"  # Supplemental Symbols and Pictographs
    "\U0001FA00-\U0001FAFF"  # Chess Symbols / Symbols & Pictographs Extended-A
    "\u231A-\u231B"          # Watch / Hourglass
    "\u23E9-\u23F3"          # Media controls / Clocks
    "\u23F8-\u23FA"          # Media controls
    "\u2600-\u2604"          # Sun / Cloud / Umbrella / Snowman / Comet
    "\u2614-\u2615"          # Umbrella with rain / Hot beverage
    "\u261D"                 # Index pointing up
    "\u2620-\u2623"          # Skull / Radioactive / Biohazard
    "\u262E-\u262F"          # Peace / Yin Yang
    "\u2638-\u263A"          # Smiling face etc.
    "\u2648-\u2653"          # Zodiac
    "\u2660\u2663\u2665\u2666"  # Suits
    "\u2668"                 # Hot springs
    "\u267B"                 # Recycling
    "\u267F"                 # Wheelchair
    "\u2692-\u2697"          # Tools / Gear-adjacent
    "\u2699"                 # Gear
    "\u269B-\u269C"          # Atom / Fleur-de-lis
    "\u26A0-\u26A1"          # Warning / High voltage
    "\u26AA-\u26AB"          # White / Black circle
    "\u26B0-\u26B1"          # Coffin / Funeral urn
    "\u26BD-\u26BE"          # Soccer / Baseball
    "\u26C4-\u26C5"          # Snowman / Sun behind cloud
    "\u26CE-\u26CF"          # Ophiuchus / Pick
    "\u26D1\u26D3\u26D4"     # Helmet / Chains / No entry
    "\u26EA\u26F0-\u26F5\u26F7-\u26FA\u26FD"  # Misc places/vehicles
    "\u2702\u2705\u2708-\u270D\u270F\u2712\u2714\u2716\u271D\u2721\u2728"
    "\u2733-\u2734\u2744\u2747\u274C\u274E\u2753-\u2755\u2757\u2763-\u2764"
    "\u2795-\u2797\u27A1\u27B0\u27BF"
    "\u2B05-\u2B07\u2B1B-\u2B1C\u2B50\u2B55"
    "\uFE0F"                 # Variation Selector-16 (emoji presentation)
    "]"
)


def _redact_secrets(text: str) -> str:
    redacted = text
    for _name, pattern, replacement in _SECRET_RULES:
        redacted = pattern.sub(replacement, redacted)
    return redacted


def _is_placeholder_secret(matched: str) -> bool:
    upper = matched.upper()
    if "REDACTED" in upper or "PLACEHOLDER" in upper:
        return True
    suffix = matched
    for sep in ("_", "-"):
        if sep in matched:
            suffix = matched.rsplit(sep, 1)[-1]
            break
    if _REPEATED_CHAR_RE.match(suffix):
        return True
    return False


def _is_within(path_real: str, root_real: str) -> bool:
    try:
        return os.path.commonpath([path_real, root_real]) == root_real
    except ValueError:
        return False


def _parse_excludes(raw_values: list[str] | None) -> list[str]:
    patterns: list[str] = []
    if not raw_values:
        return patterns
    for item in raw_values:
        for part in item.split(","):
            cleaned = part.strip().replace("\\", "/")
            if cleaned:
                if cleaned.startswith("./"):
                    cleaned = cleaned[2:]
                patterns.append(cleaned)
    return patterns


def _is_excluded(rel_posix: str, name: str, is_dir: bool, patterns: list[str]) -> bool:
    if is_dir and name in DEFAULT_EXCLUDE_DIRS:
        return True
    for pat in patterns:
        norm_pat = pat.rstrip("/")
        if norm_pat.endswith("/**"):
            prefix = norm_pat[:-3].rstrip("/")
            if rel_posix == prefix or rel_posix.startswith(prefix + "/"):
                return True
        if fnmatch.fnmatch(rel_posix, norm_pat) or fnmatch.fnmatch(name, norm_pat):
            return True
        if is_dir and fnmatch.fnmatch(rel_posix + "/", pat):
            return True
    return False


def _strip_inline_code(line: str) -> str:
    """Replace inline code spans with spaces of equal length so indices stay clean."""
    out: list[str] = []
    i = 0
    n = len(line)
    while i < n:
        if line[i] == "`":
            j = i
            while j < n and line[j] == "`":
                j += 1
            ticks = j - i
            close_idx = line.find("`" * ticks, j)
            if close_idx != -1:
                end_idx = close_idx + ticks
                out.append(" " * (end_idx - i))
                i = end_idx
                continue
            out.append(line[i:j])
            i = j
            continue
        out.append(line[i])
        i += 1
    return "".join(out)


def _strip_inline_yaml_comment(value: str) -> str:
    """Strip an unquoted trailing YAML comment (' # ...')."""
    in_single = False
    in_double = False
    i = 0
    while i < len(value):
        ch = value[i]
        if ch == "\\" and in_double:
            i += 2
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            if i == 0 or value[i - 1].isspace():
                return value[:i].rstrip()
        i += 1
    return value.rstrip()


def _has_balanced_outer_quotes(value: str, quote_char: str) -> bool:
    if len(value) < 2 or value[0] != quote_char:
        return False
    if quote_char == "'":
        i = 1
        while i < len(value):
            if value[i] == "'":
                if i + 1 < len(value) and value[i + 1] == "'":
                    i += 2
                    continue
                return value[i + 1 :].strip() == ""
            i += 1
        return False
    i = 1
    while i < len(value):
        if value[i] == "\\":
            i += 2
            continue
        if value[i] == '"':
            return value[i + 1 :].strip() == ""
        i += 1
    return False


def _add_finding(
    findings: list[dict[str, Any]],
    severity: str,
    code: str,
    path: str,
    message: str,
    line: int | None = None,
) -> None:
    entry: dict[str, Any] = {
        "severity": severity,
        "code": code,
        "path": path,
        "message": _redact_secrets(message),
    }
    if line is not None:
        entry["line"] = line
    findings.append(entry)


def _check_frontmatter(lines: list[str], rel_posix: str, findings: list[dict[str, Any]]) -> None:
    if not lines:
        return
    first = lines[0].lstrip("\ufeff")
    if first.strip() != "---":
        return

    close_idx: int | None = None
    for idx in range(1, len(lines)):
        stripped = lines[idx].strip()
        if stripped in ("---", "..."):
            close_idx = idx
            break

    if close_idx is None:
        _add_finding(
            findings,
            "P1",
            "frontmatter_unclosed",
            rel_posix,
            "YAML frontmatter opened on line 1 is missing a closing '---' delimiter.",
            line=1,
        )
        return

    seen_keys: dict[str, int] = {}
    in_block_scalar = False
    block_indent = 0
    current_key: str | None = None

    for idx in range(1, close_idx):
        lineno = idx + 1
        raw = lines[idx]
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue

        leading_ws = raw[: len(raw) - len(raw.lstrip(" \t"))]
        if "\t" in leading_ws:
            _add_finding(
                findings,
                "P1",
                "frontmatter_tab_indent",
                rel_posix,
                "Tab indentation in YAML frontmatter; use spaces instead.",
                line=lineno,
            )
            continue

        indent = len(leading_ws)

        if in_block_scalar:
            if indent > block_indent:
                continue
            in_block_scalar = False

        if indent == 0:
            if stripped.startswith("- ") or stripped == "-":
                if current_key is None:
                    _add_finding(
                        findings,
                        "P1",
                        "frontmatter_invalid_line",
                        rel_posix,
                        "Unexpected top-level YAML sequence item without a preceding key.",
                        line=lineno,
                    )
                continue

            match = _FRONTMATTER_KEY_RE.match(raw)
            if not match:
                _add_finding(
                    findings,
                    "P1",
                    "frontmatter_invalid_line",
                    rel_posix,
                    f"Invalid YAML frontmatter line: {stripped[:80]}",
                    line=lineno,
                )
                continue

            key = match.group(1)
            raw_val = match.group(2).strip()
            current_key = key

            if key in seen_keys:
                _add_finding(
                    findings,
                    "P1",
                    "frontmatter_duplicate_key",
                    rel_posix,
                    f"Duplicate frontmatter key '{key}' (first defined on line {seen_keys[key]}).",
                    line=lineno,
                )
            else:
                seen_keys[key] = lineno

            val = _strip_inline_yaml_comment(raw_val)
            if not val:
                continue
            if _BLOCK_SCALAR_RE.match(val):
                in_block_scalar = True
                block_indent = 0
                continue
            if val[0] in ("'", '"'):
                if not _has_balanced_outer_quotes(val, val[0]):
                    _add_finding(
                        findings,
                        "P1",
                        "frontmatter_invalid_syntax",
                        rel_posix,
                        f"Unterminated or malformed quoted value for frontmatter key '{key}'.",
                        line=lineno,
                    )
                continue
            if val[0] in ("[", "{"):
                continue
            if ": " in val or val.endswith(":"):
                _add_finding(
                    findings,
                    "P1",
                    "frontmatter_unquoted_colon",
                    rel_posix,
                    f"Unquoted colon hazard in frontmatter value for key '{key}'. Wrap the value in double quotes.",
                    line=lineno,
                )
        else:
            # Nested mapping/list entry: still guard against unquoted colon hazard.
            if stripped.startswith("- "):
                item_val = stripped[2:].strip()
                item_match = _FRONTMATTER_KEY_RE.match(item_val)
                if item_match:
                    raw_val = item_match.group(2).strip()
                else:
                    continue
            else:
                sub_match = _FRONTMATTER_KEY_RE.match(stripped)
                if not sub_match:
                    continue
                raw_val = sub_match.group(2).strip()

            val = _strip_inline_yaml_comment(raw_val)
            if not val:
                continue
            if _BLOCK_SCALAR_RE.match(val):
                in_block_scalar = True
                block_indent = indent
                continue
            if val[0] in ("'", '"', "[", "{"):
                if val[0] in ("'", '"') and not _has_balanced_outer_quotes(val, val[0]):
                    _add_finding(
                        findings,
                        "P1",
                        "frontmatter_invalid_syntax",
                        rel_posix,
                        "Unterminated or malformed quoted value in nested frontmatter field.",
                        line=lineno,
                    )
                continue
            if ": " in val or val.endswith(":"):
                _add_finding(
                    findings,
                    "P1",
                    "frontmatter_unquoted_colon",
                    rel_posix,
                    "Unquoted colon hazard in nested YAML frontmatter value. Wrap the value in double quotes.",
                    line=lineno,
                )


def _check_secrets(lines: list[str], rel_posix: str, findings: list[dict[str, Any]]) -> None:
    for idx, line in enumerate(lines, start=1):
        for rule_name, pattern, replacement in _SECRET_RULES:
            for match in pattern.finditer(line):
                token = match.group(0)
                if rule_name != "private_key_block" and _is_placeholder_secret(token):
                    continue
                _add_finding(
                    findings,
                    "P0",
                    "plaintext_secret",
                    rel_posix,
                    f"Potential plaintext secret detected ({rule_name}): {replacement}",
                    line=idx,
                )


def _check_conflict_copy(
    rel_posix: str,
    filename: str,
    all_md_rel_lower: set[str],
    findings: list[dict[str, Any]],
) -> None:
    if _CONFLICT_SYNCTHING_RE.search(filename) or _CONFLICT_PHRASE_RE.search(filename):
        _add_finding(
            findings,
            "P1",
            "sync_conflict_copy",
            rel_posix,
            f"Cloud sync conflict copy filename detected: '{filename}'.",
        )
        return

    if _CONFLICT_NUM2_RE.search(filename):
        _add_finding(
            findings,
            "P1",
            "sync_conflict_copy",
            rel_posix,
            f"Possible cloud sync conflict copy detected: '{filename}'.",
        )
        return

    m = _CONFLICT_NUM_RE.match(filename)
    if m:
        base_name = m.group(1) + ".md"
        parent = rel_posix.rsplit("/", 1)[0] if "/" in rel_posix else ""
        sibling_rel = (f"{parent}/{base_name}" if parent else base_name).lower()
        if sibling_rel in all_md_rel_lower:
            _add_finding(
                findings,
                "P1",
                "sync_conflict_copy",
                rel_posix,
                f"Cloud sync conflict copy '{filename}' duplicates sibling '{base_name}'.",
            )


def _extract_wikilink_target(raw_inner: str) -> str:
    # Handle both plain aliases ([[note|Alias]]) and table-escaped aliases ([[note\|Alias]]).
    target = re.split(r"\\?\|", raw_inner, maxsplit=1)[0]
    target = target.split("#", 1)[0].strip()
    return target


def _resolve_wikilink(
    raw_target: str,
    md_by_rel_no_ext: dict[str, str],
    md_by_rel: dict[str, str],
    md_by_stem: dict[str, list[str]],
    md_by_name: dict[str, list[str]],
    asset_by_rel: set[str],
    asset_by_name: set[str],
    is_embed: bool,
) -> tuple[bool, list[str]]:
    if not raw_target:
        # Internal heading or block anchor (e.g. [[#Heading]] or [[^id]])
        return True, []

    norm = raw_target.replace("\\", "/").strip()
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.lstrip("/")
    if not norm:
        return True, []

    low = norm.lower()
    low_no_md = low[:-3] if low.endswith(".md") else low

    # 1. Exact relative path match for Markdown notes
    if low in md_by_rel:
        return True, [md_by_rel[low]]
    if low_no_md in md_by_rel_no_ext:
        return True, [md_by_rel_no_ext[low_no_md]]

    # 2. Exact relative path / basename match for non-Markdown attachments
    if low in asset_by_rel:
        return True, []
    if "/" not in low and low in asset_by_name:
        return True, []
    if "/" in low:
        suffix = "/" + low
        if any(a.endswith(suffix) for a in asset_by_rel):
            return True, []

    # 3. Basename stem / filename match for Markdown notes
    if "/" not in low:
        if low in md_by_name:
            return True, md_by_name[low]
        if low_no_md in md_by_stem:
            return True, md_by_stem[low_no_md]
    else:
        # 4. Suffix path match (Obsidian allows partial folder/note links)
        suffix_no_md = "/" + low_no_md
        matches = [
            canonical
            for key, canonical in md_by_rel_no_ext.items()
            if key.endswith(suffix_no_md)
        ]
        if matches:
            return True, matches

    # Embeds without .md that match an asset suffix
    if is_embed and low in asset_by_name:
        return True, []

    return False, []


def _scan_body_lines(
    content: str,
    lines: list[str],
    rel_posix: str,
    md_by_rel_no_ext: dict[str, str],
    md_by_rel: dict[str, str],
    md_by_stem: dict[str, list[str]],
    md_by_name: dict[str, list[str]],
    asset_by_rel: set[str],
    asset_by_name: set[str],
    inbound_links: dict[str, set[str]],
    findings: list[dict[str, Any]],
) -> None:
    # Mask HTML comments while preserving line count.
    masked_content = _HTML_COMMENT_RE.sub(
        lambda m: re.sub(r"[^\r\n]", " ", m.group(0)), content
    )
    masked_lines = masked_content.splitlines()

    in_fence = False
    fence_char = ""
    fence_len = 0

    for idx, masked_line in enumerate(masked_lines):
        lineno = idx + 1
        raw_line = lines[idx] if idx < len(lines) else masked_line

        fence_match = _FENCE_OPEN_RE.match(raw_line)
        if not in_fence:
            if fence_match:
                marker = fence_match.group(1)
                in_fence = True
                fence_char = marker[0]
                fence_len = len(marker)
                continue
        else:
            stripped_raw = raw_line.strip()
            if (
                stripped_raw
                and set(stripped_raw) == {fence_char}
                and len(stripped_raw) >= fence_len
                and len(raw_line) - len(raw_line.lstrip(" ")) <= 3
            ):
                in_fence = False
                fence_char = ""
                fence_len = 0
            continue

        heading_match = _HEADING_RE.match(raw_line)
        if heading_match and _EMOJI_RE.search(heading_match.group(1)):
            _add_finding(
                findings,
                "P2",
                "emoji_in_heading",
                rel_posix,
                f"Emoji character detected in heading: {heading_match.group(1).strip()[:80]}",
                line=lineno,
            )

        code_stripped = _strip_inline_code(masked_line)
        for wl_match in _WIKILINK_RE.finditer(code_stripped):
            is_embed = wl_match.group(1) == "!"
            raw_inner = wl_match.group(2)
            target = _extract_wikilink_target(raw_inner)
            resolved, target_notes = _resolve_wikilink(
                target,
                md_by_rel_no_ext=md_by_rel_no_ext,
                md_by_rel=md_by_rel,
                md_by_stem=md_by_stem,
                md_by_name=md_by_name,
                asset_by_rel=asset_by_rel,
                asset_by_name=asset_by_name,
                is_embed=is_embed,
            )
            if not resolved:
                _add_finding(
                    findings,
                    "P1",
                    "broken_wikilink",
                    rel_posix,
                    f"Broken wikilink target '[[{target}]]' does not match any note or asset in vault.",
                    line=lineno,
                )
            else:
                for tgt in target_notes:
                    if tgt != rel_posix:
                        inbound_links.setdefault(tgt, set()).add(rel_posix)


def audit_vault(
    vault_arg: str,
    excludes: list[str],
    max_files: int,
    check_orphans: bool,
) -> tuple[dict[str, Any], int]:
    if max_files <= 0:
        return (
            {
                "ok": False,
                "read_only": True,
                "mutations": 0,
                "vault": vault_arg,
                "files_scanned": 0,
                "truncated": False,
                "p0_count": 0,
                "p1_count": 0,
                "p2_count": 0,
                "findings": [],
                "error": "--max-files must be a positive integer.",
            },
            EXIT_FAIL,
        )

    raw_vault = Path(vault_arg).expanduser()
    try:
        st = os.lstat(raw_vault)
    except OSError as exc:
        return (
            {
                "ok": False,
                "read_only": True,
                "mutations": 0,
                "vault": str(raw_vault),
                "files_scanned": 0,
                "truncated": False,
                "p0_count": 0,
                "p1_count": 0,
                "p2_count": 0,
                "findings": [],
                "error": f"Vault root is not accessible: {exc}",
            },
            EXIT_FAIL,
        )

    if stat.S_ISLNK(st.st_mode):
        return (
            {
                "ok": False,
                "read_only": True,
                "mutations": 0,
                "vault": str(raw_vault),
                "files_scanned": 0,
                "truncated": False,
                "p0_count": 0,
                "p1_count": 0,
                "p2_count": 0,
                "findings": [],
                "error": "Vault root cannot be a symlink (fail-closed).",
            },
            EXIT_FAIL,
        )

    if not stat.S_ISDIR(st.st_mode):
        return (
            {
                "ok": False,
                "read_only": True,
                "mutations": 0,
                "vault": str(raw_vault),
                "files_scanned": 0,
                "truncated": False,
                "p0_count": 0,
                "p1_count": 0,
                "p2_count": 0,
                "findings": [],
                "error": "Vault root path is not a directory.",
            },
            EXIT_FAIL,
        )

    vault_root_real = os.path.realpath(raw_vault)
    findings: list[dict[str, Any]] = []
    md_entries: list[tuple[str, str, Path]] = []  # (rel_posix, filename, full_path)
    asset_by_rel: set[str] = set()
    asset_by_name: set[str] = set()
    truncated = False

    def _walk_error(exc: OSError) -> None:
        bad_path = exc.filename or str(raw_vault)
        try:
            rel = os.path.relpath(bad_path, vault_root_real).replace(os.sep, "/")
        except ValueError:
            rel = str(bad_path)
        _add_finding(
            findings,
            "P1",
            "read_error",
            rel,
            f"Unable to inspect directory entry: {exc}",
        )

    for dirpath, dirnames, filenames in os.walk(
        vault_root_real, topdown=True, followlinks=False, onerror=_walk_error
    ):
        dirnames.sort()
        filenames.sort()

        kept_dirs: list[str] = []
        for dname in dirnames:
            full = os.path.join(dirpath, dname)
            rel_posix = os.path.relpath(full, vault_root_real).replace(os.sep, "/")
            if ".." in Path(rel_posix).parts:
                _add_finding(
                    findings,
                    "P1",
                    "symlink_escape",
                    rel_posix,
                    "Path traversal segment rejected inside vault.",
                )
                continue
            try:
                dst = os.lstat(full)
            except OSError as exc:
                _add_finding(findings, "P1", "read_error", rel_posix, f"lstat failed: {exc}")
                continue
            if stat.S_ISLNK(dst.st_mode):
                target_real = os.path.realpath(full)
                if not _is_within(target_real, vault_root_real):
                    _add_finding(
                        findings,
                        "P1",
                        "symlink_escape",
                        rel_posix,
                        "Directory symlink escapes vault root and was not followed.",
                    )
                else:
                    _add_finding(
                        findings,
                        "P2",
                        "symlink_skipped",
                        rel_posix,
                        "In-vault directory symlink skipped without following.",
                    )
                continue
            if _is_excluded(rel_posix, dname, is_dir=True, patterns=excludes):
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in filenames:
            full = os.path.join(dirpath, fname)
            rel_posix = os.path.relpath(full, vault_root_real).replace(os.sep, "/")
            if ".." in Path(rel_posix).parts:
                _add_finding(
                    findings,
                    "P1",
                    "symlink_escape",
                    rel_posix,
                    "Path traversal segment rejected inside vault.",
                )
                continue
            try:
                fst = os.lstat(full)
            except OSError as exc:
                _add_finding(findings, "P1", "read_error", rel_posix, f"lstat failed: {exc}")
                continue
            if stat.S_ISLNK(fst.st_mode):
                target_real = os.path.realpath(full)
                if not _is_within(target_real, vault_root_real):
                    _add_finding(
                        findings,
                        "P1",
                        "symlink_escape",
                        rel_posix,
                        "File symlink escapes vault root and was not followed.",
                    )
                else:
                    _add_finding(
                        findings,
                        "P2",
                        "symlink_skipped",
                        rel_posix,
                        "In-vault file symlink skipped without following.",
                    )
                continue
            if not stat.S_ISREG(fst.st_mode):
                continue
            if _is_excluded(rel_posix, fname, is_dir=False, patterns=excludes):
                continue

            ext = os.path.splitext(fname)[1].lower()
            if ext in _MARKDOWN_EXTS:
                if len(md_entries) >= max_files:
                    if not truncated:
                        truncated = True
                        _add_finding(
                            findings,
                            "P2",
                            "max_files_reached",
                            rel_posix,
                            f"Scan reached --max-files limit ({max_files}); remaining Markdown files skipped.",
                        )
                    continue
                md_entries.append((rel_posix, fname, Path(full)))
            else:
                low_rel = rel_posix.lower()
                asset_by_rel.add(low_rel)
                asset_by_name.add(fname.lower())

    # Build lookup indexes for wikilink resolution.
    md_by_rel_no_ext: dict[str, str] = {}
    md_by_rel: dict[str, str] = {}
    md_by_stem: dict[str, list[str]] = {}
    md_by_name: dict[str, list[str]] = {}
    all_md_rel_lower: set[str] = set()

    for rel_posix, fname, _full_path in md_entries:
        low_rel = rel_posix.lower()
        all_md_rel_lower.add(low_rel)
        md_by_rel[low_rel] = rel_posix
        stem_rel = os.path.splitext(low_rel)[0]
        md_by_rel_no_ext[stem_rel] = rel_posix
        fname_low = fname.lower()
        stem_low = os.path.splitext(fname_low)[0]
        md_by_name.setdefault(fname_low, []).append(rel_posix)
        md_by_stem.setdefault(stem_low, []).append(rel_posix)

    inbound_links: dict[str, set[str]] = {}
    files_scanned = 0

    for rel_posix, fname, full_path in md_entries:
        if _EMOJI_RE.search(fname):
            _add_finding(
                findings,
                "P2",
                "emoji_in_filename",
                rel_posix,
                f"Emoji character detected in filename: '{fname}'.",
            )

        _check_conflict_copy(rel_posix, fname, all_md_rel_lower, findings)

        try:
            file_size = os.lstat(full_path).st_size
        except OSError as exc:
            _add_finding(findings, "P1", "read_error", rel_posix, f"Unable to stat file: {exc}")
            continue

        if file_size > MAX_FILE_BYTES:
            _add_finding(
                findings,
                "P2",
                "oversized_file",
                rel_posix,
                f"File exceeds {MAX_FILE_BYTES} bytes ({file_size} bytes); skipped.",
            )
            continue

        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as handle:
                content = handle.read()
        except OSError as exc:
            _add_finding(findings, "P1", "read_error", rel_posix, f"Unable to read file: {exc}")
            continue

        files_scanned += 1
        lines = content.splitlines()

        _check_frontmatter(lines, rel_posix, findings)
        _check_secrets(lines, rel_posix, findings)
        _scan_body_lines(
            content=content,
            lines=lines,
            rel_posix=rel_posix,
            md_by_rel_no_ext=md_by_rel_no_ext,
            md_by_rel=md_by_rel,
            md_by_stem=md_by_stem,
            md_by_name=md_by_name,
            asset_by_rel=asset_by_rel,
            asset_by_name=asset_by_name,
            inbound_links=inbound_links,
            findings=findings,
        )

    if check_orphans:
        for rel_posix, fname, _full_path in md_entries:
            if fname.lower() in INDEX_ENTRY_NAMES:
                continue
            if not inbound_links.get(rel_posix):
                _add_finding(
                    findings,
                    "P2",
                    "orphan_note",
                    rel_posix,
                    "Orphan note has 0 inbound wikilinks from other scanned notes.",
                )

    p0_count = sum(1 for f in findings if f["severity"] == "P0")
    p1_count = sum(1 for f in findings if f["severity"] == "P1")
    p2_count = sum(1 for f in findings if f["severity"] == "P2")
    ok = p0_count == 0 and p1_count == 0

    report: dict[str, Any] = {
        "ok": ok,
        "read_only": True,
        "mutations": 0,
        "vault": vault_root_real,
        "files_scanned": files_scanned,
        "truncated": truncated,
        "p0_count": p0_count,
        "p1_count": p1_count,
        "p2_count": p2_count,
        "findings": findings,
    }
    return report, (EXIT_OK if ok else EXIT_FAIL)


def _format_human(report: dict[str, Any]) -> str:
    if "error" in report and not report.get("ok"):
        return f"ERROR: {report['error']}"
    status = "PASS" if report["ok"] else "FAIL"
    lines = [
        f"Vault Hygiene Audit: {status}",
        f"  vault: {report['vault']}",
        f"  files_scanned: {report['files_scanned']} (truncated={report['truncated']})",
        f"  counts: P0={report['p0_count']} P1={report['p1_count']} P2={report['p2_count']}",
    ]
    for finding in report["findings"]:
        loc = f"{finding['path']}:{finding['line']}" if "line" in finding else finding["path"]
        lines.append(f"  [{finding['severity']}] {finding['code']} {loc} - {finding['message']}")
    return "\n".join(lines)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="vault_hygiene_check.py",
        description=(
            "Strictly read-only Obsidian/Markdown vault hygiene auditor "
            "(frontmatter, secrets, wikilinks, emoji, sync conflicts, orphans) with --json output."
        ),
    )
    parser.add_argument(
        "--vault",
        required=True,
        help="Path to the Markdown vault root directory (symlinked roots are rejected).",
    )
    parser.add_argument(
        "--exclude",
        action="append",
        default=[],
        help="Comma-separated glob pattern(s) to exclude in addition to .obsidian, .trash, .git, _archive.",
    )
    parser.add_argument(
        "--max-files",
        type=int,
        default=DEFAULT_MAX_FILES,
        help=f"Maximum number of Markdown files to scan (default: {DEFAULT_MAX_FILES}).",
    )
    parser.add_argument(
        "--check-orphans",
        action="store_true",
        help="Emit P2 findings for non-index notes with zero inbound wikilinks.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON output on stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    excludes = _parse_excludes(args.exclude)
    report, exit_code = audit_vault(
        vault_arg=args.vault,
        excludes=excludes,
        max_files=args.max_files,
        check_orphans=args.check_orphans,
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        print(_format_human(report))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
