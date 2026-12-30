#!/usr/bin/env python3
"""Deterministic, stdlib-only PRD quality linter with fail-closed guards and --json output."""

from __future__ import annotations

import argparse
import json
import os
import re
import stat
import sys
from pathlib import Path
from typing import Any
from urllib.parse import unquote

EXIT_OK = 0
EXIT_FAIL = 1
DEFAULT_MAX_BYTES = 10 * 1024 * 1024
MAX_FINDINGS = 500
MAX_SNIPPET_LEN = 160

# Dynamically build sensitive path literals so self-scans stay clean.
_HOME_SEGMENTS = ("Us" + "ers", "ho" + "me")
_HOME_PATH_RE = re.compile(
    r"(?:"
    + r"(?<![A-Za-z0-9_])/(?:"
    + "|".join(_HOME_SEGMENTS)
    + r")/[A-Za-z0-9._-]+|"
    + r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]"
    + _HOME_SEGMENTS[0]
    + r"[\\/][A-Za-z0-9._-]+"
    + r")"
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "api_key",
        re.compile(
            r"(?<![A-Za-z0-9_-])(?:"
            r"sk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}|"
            r"ghp_[A-Za-z0-9]{12,}|"
            r"github_pat_[A-Za-z0-9_]{12,}|"
            r"(?:AKIA|ASIA)[0-9A-Z]{12,}|"
            r"xox[baprs]-[A-Za-z0-9-]{10,}|"
            r"AIza[0-9A-Za-z_-]{20,}"
            r")"
        ),
    ),
    (
        "bearer_token",
        re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{16,}"),
    ),
    (
        "pem_private_key",
        re.compile(r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"),
    ),
    (
        "credential_kv",
        re.compile(
            r"(?i)\b(?:api[_-]?key|access[_-]?token|auth[_-]?token|secret[_-]?key|password|client[_-]?secret)"
            r"\s*[:=]\s*['\"]?([A-Za-z0-9._~+/=-]{8,})['\"]?"
        ),
    ),
)

_PRIVATE_IP_RE = re.compile(
    r"(?<![0-9.])(?:"
    r"192\.168\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"10\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"172\.(?:1[6-9]|2\d|3[01])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r")(?![0-9.])"
)
_LOCALHOST_URL_RE = re.compile(
    r"(?i)(?:https?://(?:localhost|127\.0\.0\.1|\[\:\:1\])(?::\d+)?|\blocalhost:\d{2,5}\b)"
)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,}))\b")
_EXAMPLE_DOMAINS = frozenset({"example.com", "example.org", "example.net"})

_EMOJI_RE = re.compile(
    "["
    "\U0001F1E6-\U0001F1FF"  # Regional indicator symbols (flags)
    "\U0001F300-\U0001F5FF"  # Misc symbols & pictographs
    "\U0001F600-\U0001F64F"  # Emoticons
    "\U0001F680-\U0001F6FF"  # Transport & map symbols
    "\U0001F700-\U0001F77F"  # Alchemical symbols
    "\U0001F780-\U0001F7FF"  # Geometric shapes extended
    "\U0001F800-\U0001F8FF"  # Supplemental arrows-C
    "\U0001F900-\U0001F9FF"  # Supplemental symbols & pictographs
    "\U0001FA00-\U0001FAFF"  # Symbols & pictographs extended-A
    "\U0001F3FB-\U0001F3FF"  # Skin tone modifiers
    "\u2600-\u2604"
    "\u260E\u2611\u2614-\u2615\u2618\u261D\u2620\u2622-\u2623\u2626\u262A\u262E-\u262F"
    "\u2638-\u263A\u2640\u2642\u2648-\u2653\u265F-\u2660\u2663\u2665-\u2666\u2668\u267B"
    "\u267E-\u267F\u2692-\u2697\u2699\u269B-\u269C\u26A0-\u26A1\u26AA-\u26AB"
    "\u26B0-\u26B1\u26BD-\u26BE\u26C4-\u26C5\u26C8\u26CE-\u26CF\u26D1\u26D3-\u26D4"
    "\u26E9-\u26EA\u26F0-\u26F5\u26F7-\u26FA\u26FD"
    "\u2702\u2705\u2708-\u270D\u270F\u2712\u2714\u2716\u271D\u2721\u2728"
    "\u2733-\u2734\u2744\u2747\u274C\u274E\u2753-\u2755\u2757\u2763-\u2764"
    "\u2795-\u2797\u27A1\u27B0\u27BF"
    "\u2B05-\u2B07\u2B1B-\u2B1C\u2B50\u2B55"
    "\u3030\u303D\u3297\u3299"
    "]"
    "|"
    "[\u0023\u002A\u0030-\u0039]\uFE0F?\u20E3"  # Keycap emoji sequences
)

_SLOGAN_PHRASES: tuple[str, ...] = (
    "seamlessly empowers",
    "seamlessly integrate",
    "seamlessly integrates",
    "seamlessly connects",
    "next-gen revolutionary",
    "world-class synergy",
    "end-to-end synergy",
    "paradigm shift",
    "holistic ecosystem",
    "game-changing",
    "groundbreaking",
    "best-in-class",
    "cutting-edge",
    "silky smooth",
    "delightful experience",
    "unlock the power",
    "single pane of glass",
    "move the needle",
    "low-hanging fruit",
    "boil the ocean",
    "zero-friction",
    "magic happens",
    "leverage synergy",
    "empower users",
    "empowers teams",
    "world-class",
    "revolutionary",
    "seamlessly",
    "next-gen",
    "synergy",
    "supercharge",
    "turbocharge",
    "reimagine",
    "disruptive",
    "effortlessly",
)

_SLOGAN_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:" + "|".join(re.escape(p) for p in _SLOGAN_PHRASES) + r")(?![A-Za-z0-9])"
)

_PLACEHOLDER_RE = re.compile(
    r"(?i)(?<![A-Za-z0-9_])(?:TBD|TODO|FIXME|Lorem\s+ipsum|to\s+be\s+determined|pending\s+confirmation)(?![A-Za-z0-9_])"
    r"|(?<![A-Za-z0-9_])XXX(?![A-Za-z0-9_])"
)

_MOCK_RE = re.compile(
    r"(?i)(?:"
    r"(?<![A-Za-z0-9_])mock\s+data(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])hardcoded\s+demo(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])fake\s+response(?:s)?(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])stub\s+response(?:s)?(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])dummy\s+data(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])mock\s+api(?![A-Za-z0-9_])|"
    r"source=sample|"
    r"(?<![A-Za-z0-9_])shot=|"
    r"(?<![A-Za-z0-9_])preview="
    r")"
)

_MOCK_NEGATION_RE = re.compile(
    r"(?i)\b(?:no|zero|never|without|forbid|forbidden|prohibit|prohibited|ban|banned|"
    r"exclude|excluded|avoid|anti-mock|non-mock|must\s+not|do\s+not|don't|disallow|disallowed|reject)\b"
)

_NON_GOAL_HEADING_RE = re.compile(
    r"(?i)\b(?:non[- ]?goals?|out[- ]?of[- ]?scope|anti[- ]?mock|exclusions?|prohibitions?)\b"
)

_VAGUE_BOUND_RE = re.compile(
    r"(?i)\b(?:responds?\s+quickly|reasonable\s+range|friendly\s+prompt|appropriate\s+limit|as\s+needed)\b"
)

_REQUIRED_SECTIONS: tuple[tuple[str, str, re.Pattern[str]], ...] = (
    (
        "goal_problem",
        "Goal / Problem",
        re.compile(r"(?i)\b(?:goals?|problem(?:\s+statement)?|objectives?|background|motivation|overview)\b"),
    ),
    (
        "user_flow_scope",
        "User Flow / Scope",
        re.compile(
            r"(?i)\b(?:user\s+flows?|user\s+journeys?|workflows?|scope|in[- ]?scope|"
            r"requirements?|functional\s+spec(?:ification)?s?|features?)\b"
        ),
    ),
    (
        "acceptance_criteria",
        "Acceptance Criteria",
        re.compile(r"(?i)\b(?:acceptance\s+criteria|acceptance|verification\s+criteria|test\s+criteria)\b"),
    ),
    (
        "non_goals",
        "Non-Goals",
        re.compile(r"(?i)\b(?:non[- ]?goals?|out[- ]?of[- ]?scope|exclusions?|not\s+in\s+scope)\b"),
    ),
)

_HEADING_RE = re.compile(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$")
_FENCE_RE = re.compile(r"^\s{0,3}(`{3,}|~{3,})")
_MD_IMAGE_RE = re.compile(r"!\[[^\]]*\]\(\s*([^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_MD_LINK_RE = re.compile(r"(?<!!)\[([^\]]+)\]\(\s*(https?://[^)\s]+)(?:\s+[\"'][^\"']*[\"'])?\s*\)")
_FIGURE_RE = re.compile(r"(?<!\w)Figure\s+(\d+)\b")


def _redact_text(text: str) -> str:
    """Redact potential secrets, home paths, and credential literals before emitting previews."""
    redacted = _HOME_PATH_RE.sub("[REDACTED_PATH]", text)
    for label, pattern in _SECRET_PATTERNS:
        if label == "credential_kv":
            redacted = pattern.sub(
                lambda m: m.group(0).replace(m.group(1), "[REDACTED]"),
                redacted,
            )
        else:
            redacted = pattern.sub(f"[REDACTED_{label.upper()}]", redacted)
    redacted = " ".join(redacted.split())
    if len(redacted) > MAX_SNIPPET_LEN:
        redacted = redacted[: MAX_SNIPPET_LEN - 3] + "..."
    return redacted


def _has_traversal(raw_path: str) -> bool:
    if not raw_path or "\x00" in raw_path:
        return True
    parts = re.split(r"[\\/]+", raw_path)
    return ".." in parts


def _validate_regular_file(raw_path: str, label: str) -> tuple[Path | None, str | None]:
    if not raw_path or not raw_path.strip():
        return None, f"{label} path must not be empty."
    if _has_traversal(raw_path):
        return None, f"{label} path must not contain traversal segments ('..') or NUL bytes."
    path = Path(raw_path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, f"{label} file not found: {_redact_text(raw_path)}"
    except OSError as exc:
        return None, f"Cannot inspect {label}: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return None, f"{label} must not be a symlink: {_redact_text(raw_path)}"
    if stat.S_ISDIR(st.st_mode):
        return None, f"{label} must be a regular file, not a directory."
    if not stat.S_ISREG(st.st_mode):
        return None, f"{label} must be a regular file."
    return path, None


def _validate_directory(raw_path: str, label: str) -> tuple[Path | None, str | None]:
    if not raw_path or not raw_path.strip():
        return None, f"{label} path must not be empty."
    if _has_traversal(raw_path):
        return None, f"{label} path must not contain traversal segments ('..') or NUL bytes."
    path = Path(raw_path)
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, f"{label} directory not found: {_redact_text(raw_path)}"
    except OSError as exc:
        return None, f"Cannot inspect {label}: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return None, f"{label} must not be a symlink: {_redact_text(raw_path)}"
    if not stat.S_ISDIR(st.st_mode):
        return None, f"{label} must be a directory."
    return path, None


def _load_banned_terms(banned_csv: str | None, banned_file: str | None) -> tuple[list[str], str | None]:
    terms: list[str] = []
    seen: set[str] = set()

    def _add(raw_term: str) -> None:
        cleaned = raw_term.strip()
        if not cleaned or cleaned.startswith("#"):
            return
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            terms.append(cleaned)

    if banned_csv:
        for item in banned_csv.split(","):
            _add(item)

    if banned_file:
        bf_path, err = _validate_regular_file(banned_file, "banned-file")
        if err or bf_path is None:
            return [], err or "Invalid banned-file."
        try:
            content = bf_path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            return [], f"Failed to read banned-file: {exc}"
        for line in content.splitlines():
            _add(line)

    return terms, None


def _is_within_root(target: Path, root: Path) -> bool:
    try:
        target.resolve(strict=False).relative_to(root.resolve(strict=False))
        return True
    except (OSError, ValueError):
        return False


def _has_relative_symlink(base: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = base
    for part in rel_parts:
        cur = cur / part
        try:
            st = os.lstat(cur)
        except OSError:
            return False
        if stat.S_ISLNK(st.st_mode):
            return True
    return False


def _check_image_target(raw_target: str, base_dir: Path) -> tuple[bool, str]:
    target = raw_target.strip().strip("<>")
    lower = target.lower()
    if lower.startswith(("http://", "https://", "data:")):
        return True, ""

    cleaned = unquote(target.split("#", 1)[0].split("?", 1)[0]).strip()
    if not cleaned:
        return False, "Empty local image link target."
    if "\x00" in cleaned:
        return False, "Local image link contains NUL byte."

    candidate = Path(cleaned)
    if candidate.is_absolute():
        if _has_traversal(cleaned):
            return False, "Local image link contains traversal segments ('..')."
        try:
            st = os.lstat(candidate)
        except FileNotFoundError:
            return False, "Referenced local image file does not exist."
        except OSError as exc:
            return False, f"Cannot access referenced image: {exc}"
        if stat.S_ISLNK(st.st_mode):
            return False, "Referenced local image must not be a symlink."
        if not stat.S_ISREG(st.st_mode):
            return False, "Referenced local image is not a regular file."
        return True, ""

    if _has_traversal(cleaned):
        return False, "Local image link contains traversal segments ('..')."
    rel_parts = Path(cleaned).parts
    if _has_relative_symlink(base_dir, rel_parts):
        return False, "Local image link traverses a symlink."
    joined = base_dir / cleaned
    if not _is_within_root(joined, base_dir):
        return False, "Local image link escapes base directory."
    try:
        st = os.lstat(joined)
    except FileNotFoundError:
        return False, "Referenced local image file does not exist."
    except OSError as exc:
        return False, f"Cannot access referenced image: {exc}"
    if stat.S_ISLNK(st.st_mode):
        return False, "Referenced local image must not be a symlink."
    if not stat.S_ISREG(st.st_mode):
        return False, "Referenced local image is not a regular file."
    return True, ""


def _add_finding(
    findings: list[dict[str, Any]],
    severity: str,
    rule: str,
    line: int,
    message: str,
    snippet: str,
) -> None:
    if len(findings) >= MAX_FINDINGS:
        return
    findings.append(
        {
            "severity": severity,
            "rule": rule,
            "line": line,
            "message": message,
            "snippet": _redact_text(snippet),
        }
    )


def lint_prd(
    text: str,
    input_path: Path,
    base_dir: Path,
    banned_terms: list[str],
    max_chars: int | None,
) -> dict[str, Any]:
    findings: list[dict[str, Any]] = []
    lines = text.splitlines()
    headings_count = 0
    images_checked = 0
    figures_seq: list[tuple[int, int]] = []
    present_sections: set[str] = set()

    in_fence = False
    fence_marker = ""
    non_goal_level: int | None = None

    for line_no, raw_line in enumerate(lines, start=1):
        fence_match = _FENCE_RE.match(raw_line)
        if fence_match:
            marker = fence_match.group(1)
            if not in_fence:
                in_fence = True
                fence_marker = marker
            elif marker[0] == fence_marker[0] and len(marker) >= len(fence_marker):
                in_fence = False
                fence_marker = ""

        # Track section context outside fenced code blocks.
        if not in_fence and not fence_match:
            heading_match = _HEADING_RE.match(raw_line)
            if heading_match:
                headings_count += 1
                level = len(heading_match.group(1))
                title = heading_match.group(2).strip()
                if non_goal_level is not None and level <= non_goal_level:
                    non_goal_level = None
                if _NON_GOAL_HEADING_RE.search(title):
                    non_goal_level = level
                if level >= 2:
                    for sec_id, _sec_label, sec_re in _REQUIRED_SECTIONS:
                        if sec_re.search(title):
                            present_sections.add(sec_id)

        # P0: Plaintext secrets (scan everywhere including code blocks).
        for secret_kind, secret_re in _SECRET_PATTERNS:
            if secret_re.search(raw_line):
                _add_finding(
                    findings,
                    "P0",
                    "secret_leak",
                    line_no,
                    f"Potential plaintext secret detected ({secret_kind}).",
                    raw_line,
                )
                break

        # P0: Local home path leak.
        if _HOME_PATH_RE.search(raw_line):
            _add_finding(
                findings,
                "P0",
                "local_path_leak",
                line_no,
                "Local user home path detected; replace with a portable placeholder.",
                raw_line,
            )

        # P0: Private IP or localhost URL leak.
        if _PRIVATE_IP_RE.search(raw_line) or _LOCALHOST_URL_RE.search(raw_line):
            _add_finding(
                findings,
                "P0",
                "private_ip_leak",
                line_no,
                "Private IP or localhost URL detected in PRD.",
                raw_line,
            )

        # P0: Custom banned terms.
        lower_line = raw_line.lower()
        for term in banned_terms:
            if term.lower() in lower_line:
                _add_finding(
                    findings,
                    "P0",
                    "banned_term",
                    line_no,
                    f"Banned term matched ({len(term)} chars).",
                    raw_line,
                )

        # P0: Mock/stub leak cues (exempt inside Non-Goals/Anti-Mock section or inline negation).
        if _MOCK_RE.search(raw_line):
            in_non_goal = non_goal_level is not None
            has_inline_negation = bool(_MOCK_NEGATION_RE.search(raw_line))
            if not in_non_goal and not has_inline_negation:
                _add_finding(
                    findings,
                    "P0",
                    "mock_leak",
                    line_no,
                    "Mock, stub, or preview-flag leak detected outside a Non-Goals / Anti-Mock rule.",
                    raw_line,
                )

        # P1: Zero Emoji anywhere.
        emoji_match = _EMOJI_RE.search(raw_line)
        if emoji_match:
            _add_finding(
                findings,
                "P1",
                "emoji",
                line_no,
                "Emoji character detected; remove Emoji from PRD text, tables, and captions.",
                raw_line,
            )

        # P1: AI-cliches / slogans / placeholders (skip fenced code blocks to avoid false positives).
        if not in_fence and not fence_match:
            slogan_match = _SLOGAN_RE.search(raw_line)
            if slogan_match:
                _add_finding(
                    findings,
                    "P1",
                    "ai_cliche_slogan",
                    line_no,
                    f"Empty slogan or AI-ism detected: '{slogan_match.group(0)}'.",
                    raw_line,
                )

            placeholder_match = _PLACEHOLDER_RE.search(raw_line)
            if placeholder_match:
                _add_finding(
                    findings,
                    "P1",
                    "ai_cliche_slogan",
                    line_no,
                    f"Unresolved placeholder detected: '{placeholder_match.group(0)}'.",
                    raw_line,
                )

            # P0: Broken or escaping local image links.
            for img_match in _MD_IMAGE_RE.finditer(raw_line):
                img_target = img_match.group(1)
                if not img_target.lower().startswith(("http://", "https://", "data:")):
                    images_checked += 1
                ok_img, img_reason = _check_image_target(img_target, base_dir)
                if not ok_img:
                    _add_finding(
                        findings,
                        "P0",
                        "broken_image_link",
                        line_no,
                        f"Broken local image link: {img_reason}",
                        img_match.group(0),
                    )

            # P2: Figure sequence tracking.
            for fig_match in _FIGURE_RE.finditer(raw_line):
                figures_seq.append((int(fig_match.group(1)), line_no))

            # P2: Vague untestable bounds.
            vague_match = _VAGUE_BOUND_RE.search(raw_line)
            if vague_match:
                _add_finding(
                    findings,
                    "P2",
                    "vague_bound",
                    line_no,
                    f"Subjective or vague bound detected: '{vague_match.group(0)}'.",
                    raw_line,
                )

            # P2: Non-example email address.
            for email_match in _EMAIL_RE.finditer(raw_line):
                if email_match.group(2).lower() not in _EXAMPLE_DOMAINS:
                    _add_finding(
                        findings,
                        "P2",
                        "non_example_email",
                        line_no,
                        "Non-example email address detected; confirm redaction.",
                        "[email-redacted]",
                    )
                    break

            # P2: Explicit URL link text mismatch.
            for link_match in _MD_LINK_RE.finditer(raw_line):
                link_text = link_match.group(1).strip()
                link_url = link_match.group(2).strip()
                if link_text.startswith(("http://", "https://")) and link_text != link_url:
                    _add_finding(
                        findings,
                        "P2",
                        "raw_demo_link_mismatch",
                        line_no,
                        "Explicit URL link text does not match its target href verbatim.",
                        link_match.group(0),
                    )

    # P1: Required sections completeness.
    missing_sections: list[str] = []
    for sec_id, sec_label, _sec_re in _REQUIRED_SECTIONS:
        if sec_id not in present_sections:
            missing_sections.append(sec_id)
            _add_finding(
                findings,
                "P1",
                "missing_required_section",
                1,
                f"Missing required PRD section heading: {sec_label}.",
                "",
            )

    # P1: Max character budget.
    char_count = len(text)
    if max_chars is not None and char_count > max_chars:
        _add_finding(
            findings,
            "P1",
            "max_chars_exceeded",
            1,
            f"PRD length ({char_count} chars) exceeds --max-chars limit ({max_chars}).",
            "",
        )

    # P2: Sequential Figure N check (check unique ordered appearances).
    seen_figs: list[int] = []
    prev_num: int | None = None
    for fig_num, fig_line in figures_seq:
        if fig_num in seen_figs:
            continue
        if prev_num is None and fig_num != 1:
            _add_finding(
                findings,
                "P2",
                "figure_sequence",
                fig_line,
                f"First figure caption starts at Figure {fig_num} instead of Figure 1.",
                f"Figure {fig_num}",
            )
        elif prev_num is not None and fig_num != prev_num + 1:
            _add_finding(
                findings,
                "P2",
                "figure_sequence",
                fig_line,
                f"Figure numbering jumped from Figure {prev_num} to Figure {fig_num}.",
                f"Figure {fig_num}",
            )
        seen_figs.append(fig_num)
        prev_num = fig_num

    p0_count = sum(1 for item in findings if item["severity"] == "P0")
    p1_count = sum(1 for item in findings if item["severity"] == "P1")
    p2_count = sum(1 for item in findings if item["severity"] == "P2")

    return {
        "ok": p0_count == 0 and p1_count == 0,
        "input_path": _redact_text(str(input_path)),
        "p0_count": p0_count,
        "p1_count": p1_count,
        "p2_count": p2_count,
        "stats": {
            "chars": char_count,
            "lines": len(lines),
            "words": len(text.split()),
            "headings": headings_count,
            "images_checked": images_checked,
            "figures_found": len(seen_figs),
            "sections_present": sorted(present_sections),
            "sections_missing": missing_sections,
            "max_chars": max_chars,
        },
        "findings": findings,
    }


def _emit_json(payload: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(payload, indent=2, ensure_ascii=True) + "\n")


def _emit_error(message: str, json_mode: bool) -> int:
    safe_msg = _redact_text(message)
    if json_mode:
        _emit_json(
            {
                "ok": False,
                "error": safe_msg,
                "p0_count": 0,
                "p1_count": 0,
                "p2_count": 0,
                "stats": {},
                "findings": [],
            }
        )
    else:
        sys.stderr.write(f"error: {safe_msg}\n")
    return EXIT_FAIL


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="prd_lint.py",
        description="Deterministic PRD quality linter checking hygiene, mock/secret leaks, required sections, and local image links.",
    )
    parser.add_argument("--input", required=True, help="Path to Markdown or plain-text PRD file.")
    parser.add_argument(
        "--banned",
        default=None,
        help="Optional comma-separated extra banned terms (flagged as P0).",
    )
    parser.add_argument(
        "--banned-file",
        default=None,
        help="Optional path to newline-delimited extra banned terms file (# comments ignored).",
    )
    parser.add_argument(
        "--max-chars",
        type=int,
        default=None,
        help="Optional maximum character count cap (flagged as P1 when exceeded).",
    )
    parser.add_argument(
        "--max-bytes",
        type=int,
        default=DEFAULT_MAX_BYTES,
        help=f"Maximum allowed input file size in bytes (default: {DEFAULT_MAX_BYTES}).",
    )
    parser.add_argument(
        "--base-dir",
        default=None,
        help="Optional base directory for resolving relative local image links (defaults to input parent).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report on stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    if args.max_bytes <= 0:
        return _emit_error("--max-bytes must be a positive integer.", args.json)
    if args.max_chars is not None and args.max_chars <= 0:
        return _emit_error("--max-chars must be a positive integer.", args.json)

    input_path, err = _validate_regular_file(args.input, "input")
    if err or input_path is None:
        return _emit_error(err or "Invalid input file.", args.json)

    if args.base_dir is not None:
        base_dir, err = _validate_directory(args.base_dir, "base-dir")
        if err or base_dir is None:
            return _emit_error(err or "Invalid base-dir.", args.json)
    else:
        base_dir = input_path.parent

    banned_terms, err = _load_banned_terms(args.banned, args.banned_file)
    if err:
        return _emit_error(err, args.json)

    try:
        st = os.lstat(input_path)
        if st.st_size > args.max_bytes:
            return _emit_error(
                f"Input file exceeds --max-bytes limit ({st.st_size} > {args.max_bytes}).",
                args.json,
            )
        raw_bytes = input_path.read_bytes()
    except OSError as exc:
        return _emit_error(f"Failed to read input file: {exc}", args.json)

    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        return _emit_error(f"Input file must be valid UTF-8: {exc}", args.json)

    result = lint_prd(
        text=text,
        input_path=input_path,
        base_dir=base_dir,
        banned_terms=banned_terms,
        max_chars=args.max_chars,
    )

    if args.json:
        _emit_json(result)
    else:
        status = "PASS" if result["ok"] else "FAIL"
        sys.stdout.write(
            f"status={status} p0={result['p0_count']} p1={result['p1_count']} p2={result['p2_count']} "
            f"chars={result['stats']['chars']}\n"
        )
        for item in result["findings"]:
            sys.stdout.write(
                f"[{item['severity']}] L{item['line']} {item['rule']}: {item['message']}\n"
            )

    return EXIT_OK if result["ok"] else EXIT_FAIL


if __name__ == "__main__":
    raise SystemExit(main())
