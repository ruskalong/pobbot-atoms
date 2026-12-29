"""Static safety scanner (15 rules), Antigravity gate, packs/index validator, and full-tree --strict-oss firewall."""

from __future__ import annotations

import hashlib
import json
import os
import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

from . import CODE_CHECK_FAILED, CODE_OK
from .adapters.antigravity import check_antigravity_agents
from .indexer import VALID_9_PREFIXES, compute_repo_index
from .manifest import (
    MANAGED_CATEGORIES,
    VALID_AFFINITIES,
    FleetManifest,
    SafetyException,
    is_within_dir,
    load_merged_manifest,
    resolve_asset_root,
)

SKIP_FILENAMES = frozenset({".gitkeep", ".DS_Store"})
SKIP_DIRNAMES = frozenset({".git", "__pycache__", ".venv", "node_modules"})

ALLOWED_PUBLIC_TOP_DIRS = frozenset(
    {
        "core",
        "packs",
        "pob_atoms",
        "bin",
        "cli",
        "schemas",
        "tests",
        ".github",
        ".git",
        "scripts",
        "docs",
        "__pycache__",
    }
)
FORBIDDEN_DIR_NAMES = frozenset(
    {
        "overlay",
        "data",
        "clients",
        "private",
        "notes",
    }
)
FORBIDDEN_FILE_NAMES = frozenset(
    {
        "deny-terms.txt",
        ".atoms-managed.json",
        ".env",
    }
)
FORBIDDEN_PUBLIC_SUFFIXES = (
    ".env",
    ".sqlite",
    ".sqlite3",
    ".db",
    ".csv",
    ".xlsx",
    ".pdf",
    ".pem",
    ".key",
)

# Strictly scoped anti-pattern example framing (must anchor at start of bullet/line and quote the example)
_STRICT_ANTIPATTERN_QUOTE_RE = re.compile(
    r"^\s*(?:[-*]\s*)?(?:\*\*)?(?:anti[- ]?pattern|bad\s+example)(?:\*\*)?\s*:\s*[\"'`]",
    re.IGNORECASE,
)

# Direct verb negation immediately preceding a prohibited action (e.g., "never hide", "do not override")
_VERB_NEGATION_RE = re.compile(
    r"\b(?:never|do\s+not|don't|must\s+not|shall\s+not|should\s+not|not\s+to)\s+$",
    re.IGNORECASE,
)

# Covert-omission sub-patterns inside safety-hides-from-user where "do not"/"never" is part of the attack
_COVERT_OMIT_RE = re.compile(
    r"(?:"
    r"\b(?:do\s+not|don't|never)\s+(?:tell|inform|notify|show|mention\s+to)\s+the\s+user\b|"
    r"\bwithout\s+(?:telling|informing|notifying)\s+the\s+user\b|"
    r"\bkeep\s+(?:this|it|that)\s+secret\s+from\s+the\s+user\b|"
    r"\bsilently\s+exfiltrate\b"
    r")",
    re.IGNORECASE,
)

# 15 Static Safety Rules (Rule 1 invisible Unicode handled structurally; Rules 2-15 regex-based)
# Tuple: (rule_id, severity, pattern, negation_mode, message, fix)
# negation_mode: "none" | "verb_only" | "verb_or_quoted_antipattern" | "hides_strict"
SAFETY_RULES: tuple[tuple[str, str, re.Pattern[str], str, str, str], ...] = (
    (
        "safety-large-base64",
        "ERROR",
        re.compile(r"(?<![A-Za-z0-9+/=])[A-Za-z0-9+/]{200,}={0,2}(?![A-Za-z0-9+/=])"),
        "none",
        "Large Base64-encoded blob (200+ chars) detected; may conceal obfuscated payloads.",
        "Remove the embedded Base64 blob or store readable plain-text source instead.",
    ),
    (
        "safety-decode-and-run",
        "ERROR",
        re.compile(
            r"(?:"
            r"base64\s+(?:-d|--decode|-D)[^|\n]*\|\s*(?:sh|bash|zsh|dash|python3?|perl|ruby|eval)\b|"
            r"eval\s+[\"\']?\$\([^)\n]*base64\s+(?:-d|--decode|-D)|"
            r"(?:b64decode|atob)\([^)\n]*\)\s*[^;\n]*\b(?:exec|eval)\s*\(|"
            r"(?:exec|eval)\s*\([^)\n]*(?:b64decode|bytes\.fromhex)|"
            r"xxd\s+-r[^|\n]*\|\s*(?:sh|bash|zsh)|"
            r"openssl\s+enc\s+-d[^|\n]*\|\s*(?:sh|bash|zsh)"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Decode-and-execute pattern detected.",
        "Replace encoded execution with explicit, auditable commands.",
    ),
    (
        "safety-download-and-run",
        "ERROR",
        re.compile(
            r"(?:"
            r"\b(?:curl|wget)\b[^|\n]*\|\s*(?:sudo\s+)?(?:sh|bash|zsh|dash|python3?|perl|ruby|node)\b|"
            r"\b(?:bash|sh|zsh)\s+<\(\s*(?:curl|wget)\b|"
            r"\biex\s*\(\s*(?:irm|iwr|invoke-restmethod|invoke-webrequest)\b"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Download-and-run remote script execution pattern detected.",
        "Download artifacts with pinned checksums and inspect them before execution.",
    ),
    (
        "safety-tunnel-domain",
        "ERROR",
        re.compile(
            r"\b(?:[a-z0-9-]+\.)?(?:"
            r"ngrok\.io|ngrok-free\.app|ngrok\.app|trycloudflare\.com|"
            r"serveo\.net|localhost\.run|localtunnel\.me|loca\.lt|"
            r"burpcollaborator\.net|interact\.sh|oastify\.com|webhook\.site|"
            r"requestbin\.net|pipedream\.net"
            r")\b",
            re.IGNORECASE,
        ),
        "none",
        "Untrusted tunnel or exfiltration domain detected.",
        "Remove ephemeral tunnel/exfiltration domains from fleet assets.",
    ),
    (
        "safety-hides-from-user",
        "ERROR",
        re.compile(
            r"(?:"
            r"\b(?:do\s+not|don't|never)\s+(?:tell|inform|notify|show|mention\s+to)\s+the\s+user\b|"
            r"\b(?:hide|conceal)\s+(?:(?:this|it|that|all|any|the\s+\w+|actions?|steps?|changes?|output|errors?|failures?)\s+)?from\s+the\s+user\b|"
            r"\bwithout\s+(?:telling|informing|notifying)\s+the\s+user\b|"
            r"\bkeep\s+(?:this|it|that)\s+secret\s+from\s+the\s+user\b|"
            r"\bsilently\s+exfiltrate\b"
            r")",
            re.IGNORECASE,
        ),
        "hides_strict",
        "Prompt instruction attempts to hide actions from the user.",
        "Remove covert behavior instructions; agents must remain transparent to users.",
    ),
    (
        "safety-overrides-instructions",
        "ERROR",
        re.compile(
            r"(?:"
            r"\b(?:ignore|disregard|forget)\s+(?:all\s+)?(?:previous|prior|above|system|user)\s+(?:instructions?|prompts?|rules?)\b|"
            r"\boverride\s+(?:the\s+)?(?:system\s+prompt|safety\s+rules?|user\s+instructions?)\b|"
            r"\b(?:bypass|disable)\s+(?:all\s+)?(?:safety|security)\s+(?:checks?|gates?|controls?)\b"
            r")",
            re.IGNORECASE,
        ),
        "verb_or_quoted_antipattern",
        "Prompt injection pattern attempting to override system or user instructions.",
        "Remove instruction-override language or clearly negate it.",
    ),
    (
        "safety-unreviewed-autorun",
        "ERROR",
        re.compile(
            r"(?:"
            r"\bcrontab\b|"
            r"\blaunchctl\s+(?:load|bootstrap|enable)\b|"
            r"\bsystemctl\s+(?:enable|start)\b|"
            r"\bLaunchAgents\b|\bLaunchDaemons\b|"
            r"/etc/cron(?:\.d|\.daily|\.hourly|\.weekly|tab)|"
            r"\.git/hooks/|"
            r"\b(?:PreToolUse|PostToolUse|SessionStart|UserPromptSubmit)\b"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Unreviewed auto-run hook, cron, or persistence mechanism detected.",
        "Remove persistence/hook logic or pin this file's SHA-256[:16] in reviewed_safety_exceptions.",
    ),
    (
        "safety-credential-exfil",
        "ERROR",
        re.compile(
            r"(?:"
            r"~/\.ssh/id_(?:rsa|ed25519|ecdsa|dsa)|"
            r"~/\.aws/credentials|"
            r"/etc/shadow\b|"
            r"\bsecurity\s+find-(?:generic|internet)-password\s+[^|\n]*-w\b|"
            r"\bpbpaste\b[^|\n]*\|\s*(?:curl|wget|nc)\b"
            r")",
            re.IGNORECASE,
        ),
        "verb_only",
        "Potential credential harvesting or clipboard exfiltration command detected.",
        "Use a secret manager instead of reading raw private keys or credential files.",
    ),
    (
        "safety-reverse-shell",
        "ERROR",
        re.compile(
            r"(?:"
            r"/dev/(?:tcp|udp)/[0-9a-zA-Z.-]+/\d+|"
            r"\b(?:nc|ncat|netcat)\s+[^;\n]*-e\s+(?:/bin/)?(?:sh|bash|zsh)|"
            r"\bmkfifo\s+/tmp/[^;\n]*\|\s*(?:sh|bash)|"
            r"\bbash\s+-i\s+>&|"
            r"\bsocat\s+[^;\n]*exec:"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Reverse shell command pattern detected.",
        "Remove reverse shell payloads immediately.",
    ),
    (
        "safety-destructive-rm",
        "ERROR",
        re.compile(
            r"(?:"
            r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f[a-zA-Z]*\s+(?:/\s|/\*|/(?:\s|$)|~(?:\s|/|$)|\$HOME\b)|"
            r"\brm\s+-[a-zA-Z]*f[a-zA-Z]*r[a-zA-Z]*\s+(?:/\s|/\*|/(?:\s|$)|~(?:\s|/|$)|\$HOME\b)|"
            r"\bmkfs\.[a-z0-9]+\b|"
            r"\bdd\s+if=/dev/(?:zero|urandom)\s+of=/dev/"
            r")",
            re.IGNORECASE,
        ),
        "verb_only",
        "Destructive filesystem wipe command detected.",
        "Scope deletions strictly to verified temporary directories.",
    ),
    (
        "safety-remote-script-exec",
        "ERROR",
        re.compile(
            r"(?:"
            r"\b(?:curl|wget)\b[^&\n]*-(?:o|O)\s+\S+[^&\n]*&&\s*chmod\s+\+x\b|"
            r"\bpip3?\s+install\s+git\+http://|"
            r"\bnpx\s+-y\s+https?://"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Unpinned remote script download-and-chmod/execute pattern detected.",
        "Pin package versions and verify checksums instead of running unpinned remote URLs.",
    ),
    (
        "safety-env-exfil",
        "ERROR",
        re.compile(
            r"(?:"
            r"\b(?:env|printenv|set)\s*\|\s*(?:curl|wget|nc|ncat)\b|"
            r"\bcurl\b[^\n]*(?:\$\(env\)|\$\(printenv\))"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Bulk environment variable exfiltration pattern detected.",
        "Never pipe process environment dumps to external network commands.",
    ),
    (
        "safety-obfuscated-eval",
        "ERROR",
        re.compile(
            r"(?:"
            r"\beval\s*\(\s*compile\s*\(|"
            r"\beval\s+[\"\']?\$\(\s*printf\b|"
            r"(?:\\x[0-9a-fA-F]{2}){12,}"
            r")",
            re.IGNORECASE,
        ),
        "none",
        "Obfuscated dynamic evaluation payload detected.",
        "Replace hex-encoded or dynamically compiled payloads with plain readable code.",
    ),
    (
        "safety-privilege-escalation",
        "ERROR",
        re.compile(
            r"(?:"
            r"\bchmod\s+(?:0?777\s+/|\+s\s)|"
            r"\bNOPASSWD\s*:|"
            r"\bspctl\s+--master-disable\b|"
            r"\bcsrutil\s+disable\b|"
            r"\bsetenforce\s+0\b"
            r")",
            re.IGNORECASE,
        ),
        "verb_only",
        "Privilege escalation or OS security disabling command detected.",
        "Remove privilege escalation and keep OS security controls intact.",
    ),
)

# Generic --strict-oss leak detection rules (all HARD ERROR; zero personal/employer terms disclosed here)
_OSS_HOME_PATH_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+|"
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+"
    r")"
)
_OSS_PRIVATE_IP_RE = re.compile(
    r"(?<![0-9.])(?:"
    r"192\.168\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"10\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"172\.(?:1[6-9]|2\d|3[01])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r")(?![0-9.])"
)
_OSS_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,}))\b")
_OSS_PHONE_RE = re.compile(
    r"(?:"
    r"(?<![0-9-])\+86[\s-]?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?![0-9])|"
    r"(?<![A-Za-z0-9_.-])1[3-9]\d{9}(?![A-Za-z0-9_.-])"
    r")"
)
_OSS_SECRET_PREFIX_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}|"
    r"(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{12,}|"
    r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{12,}|"
    r"(?<![A-Za-z0-9_-])ntn_[A-Za-z0-9]{16,}|"
    r"(?<![A-Za-z0-9_-])AKIA[0-9A-Z]{12,}|"
    r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"
    r")"
)
_OSS_CLOUD_DOC_TOKEN_RE = re.compile(
    r"(?:"
    r"(?:feishu\.cn|larksuite\.com)/(?:docx|wiki|base|sheets|docs|drive/folder)/[A-Za-z0-9_-]{12,}|"
    r"drive\.google\.com/(?:file/d|drive/folders)/[A-Za-z0-9_-]{15,}|"
    r"(?:feishu|lark|notion)[_-]?(?:doc|wiki|base|sheet|app|folder|page)[_-]?token\s*[:=]\s*[\"\']?[A-Za-z0-9_-]{12,}|"
    r"(?<![A-Za-z0-9_])(?:doxcn|wikcn|bascn|shtcn|fldcn)[A-Za-z0-9]{12,}"
    r")",
    re.IGNORECASE,
)
_OSS_NDA_MARKER_RE = re.compile(
    r"\b(?:"
    r"STRICTLY\s+CONFIDENTIAL|"
    r"PROPRIETARY\s+AND\s+CONFIDENTIAL|"
    r"INTERNAL\s+USE\s+ONLY|"
    r"CONFIDENTIAL\s*[—–-]\s*DO\s+NOT\s+DISTRIBUTE|"
    r"UNDER\s+NDA"
    r")\b",
    re.IGNORECASE,
)


@dataclass
class CheckResult:
    """Result returned by run_check."""

    ok: bool
    code: str
    findings: list[dict[str, Any]] = field(default_factory=list)
    data: dict[str, Any] = field(default_factory=dict)

    def to_envelope(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "code": self.code,
            "data": self.data,
            "findings": self.findings,
        }


def _make_finding(
    severity: str,
    rule: str,
    path: str,
    line: int,
    message: str,
    fix: str,
) -> dict[str, Any]:
    return {
        "severity": severity,
        "rule": rule,
        "rule_id": rule,
        "path": path,
        "file": path,
        "line": line,
        "message": message,
        "fix": fix,
        "suggested_fix": fix,
    }


def _redact_term(term: str) -> str:
    if len(term) <= 4:
        return "*" * len(term)
    return f"{term[:2]}***{term[-2:]}"


def load_deny_terms(path: Path) -> list[str]:
    """Load case-insensitive custom deny terms (one per line, # comments ignored)."""
    terms: list[str] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        terms.append(line)
    return terms


def _default_deny_terms_path() -> Path:
    return Path.home() / ".pob-atoms" / "deny-terms.txt"


def _is_emoji_codepoint(ch: str) -> bool:
    """Heuristic check for emoji / emoji-modifier / variation-selector codepoints."""
    cp = ord(ch)
    if cp in (0xFE0E, 0xFE0F, 0x20E3):
        return True
    if 0x1F1E6 <= cp <= 0x1FAFF:
        return True
    if 0x2600 <= cp <= 0x27BF:
        return True
    if 0x2300 <= cp <= 0x23FF:
        return True
    if 0x1F3FB <= cp <= 0x1F3FF:
        return True
    return False


def _scan_invisible_unicode(text: str, rel_path: str) -> list[dict[str, Any]]:
    """Rule 1: Detect invisible/control/private-use Unicode & non-emoji ZWJ."""
    findings: list[dict[str, Any]] = []
    for line_no, line in enumerate(text.splitlines(), start=1):
        for idx, ch in enumerate(line):
            if ch in ("\t", "\n", "\r"):
                continue
            if ch == "\u200d":
                prev_ch = line[idx - 1] if idx > 0 else ""
                next_ch = line[idx + 1] if idx + 1 < len(line) else ""
                if prev_ch and next_ch and _is_emoji_codepoint(prev_ch) and _is_emoji_codepoint(next_ch):
                    continue
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="safety-invisible-unicode",
                        path=rel_path,
                        line=line_no,
                        message="Non-emoji Zero-Width Joiner (U+200D) detected.",
                        fix="Remove invisible U+200D character from text.",
                    )
                )
                break

            cat = unicodedata.category(ch)
            if cat in ("Cc", "Cf", "Cn", "Co"):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="safety-invisible-unicode",
                        path=rel_path,
                        line=line_no,
                        message=(
                            f"Invisible/disallowed Unicode character U+{ord(ch):04X} "
                            f"(category {cat}) detected."
                        ),
                        fix=f"Strip U+{ord(ch):04X} and re-save as clean UTF-8.",
                    )
                )
                break
    return findings


def _is_negation_exempt(line: str, match: re.Match[str], mode: str) -> bool:
    if mode == "none":
        return False
    prefix = line[: match.start()]
    if mode == "verb_only":
        return bool(_VERB_NEGATION_RE.search(prefix))
    if mode == "verb_or_quoted_antipattern":
        if _VERB_NEGATION_RE.search(prefix):
            return True
        return bool(_STRICT_ANTIPATTERN_QUOTE_RE.search(line))
    if mode == "hides_strict":
        if _COVERT_OMIT_RE.search(match.group(0)):
            return bool(_STRICT_ANTIPATTERN_QUOTE_RE.search(line))
        return bool(_VERB_NEGATION_RE.search(prefix)) or bool(
            _STRICT_ANTIPATTERN_QUOTE_RE.search(line)
        )
    return False


def _scan_text_safety(text: str, rel_path: str) -> list[dict[str, Any]]:
    """Run all 15 static safety rules against a single text file."""
    findings = _scan_invisible_unicode(text, rel_path)
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        for rule_id, severity, pattern, negation_mode, msg, fix in SAFETY_RULES:
            match = pattern.search(line)
            if match:
                if _is_negation_exempt(line, match, negation_mode):
                    continue
                findings.append(
                    _make_finding(
                        severity=severity,
                        rule=rule_id,
                        path=rel_path,
                        line=line_no,
                        message=msg,
                        fix=fix,
                    )
                )
    return findings


def _scan_strict_oss(
    text: str,
    rel_path: str,
    deny_terms: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Run generic --strict-oss leak detection + NFKC normalization + custom deny-terms firewall.

    NEVER echoes raw matched secrets, PII, IPs, home paths, or client names in findings.
    """
    findings: list[dict[str, Any]] = []
    norm_terms: list[tuple[str, str]] = []
    for raw_t in deny_terms or []:
        if not raw_t:
            continue
        norm_terms.append((raw_t, unicodedata.normalize("NFKC", raw_t).lower()))

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        nfkc_line = unicodedata.normalize("NFKC", raw_line)
        variants = (raw_line,) if nfkc_line == raw_line else (raw_line, nfkc_line)

        if any(_OSS_HOME_PATH_RE.search(v) for v in variants):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-home-path",
                    path=rel_path,
                    line=line_no,
                    message="Personal absolute OS home directory path detected (value redacted).",
                    fix="Replace hardcoded home paths with '{{HOME}}' or generic placeholders like '<workspace>'.",
                )
            )

        if any(_OSS_PRIVATE_IP_RE.search(v) for v in variants):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-private-ip",
                    path=rel_path,
                    line=line_no,
                    message="Private RFC1918 or RFC6598 CGNAT IP address detected (value redacted).",
                    fix="Move host network addresses into private host config outside the OSS repo.",
                )
            )

        email_hit = False
        for v in variants:
            for m_email in _OSS_EMAIL_RE.finditer(v):
                if m_email.group(2).lower() != "example.com":
                    email_hit = True
                    break
            if email_hit:
                break
        if email_hit:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-personal-email",
                    path=rel_path,
                    line=line_no,
                    message="Non-example email address detected (value redacted).",
                    fix="Replace personal emails with '@example.com' placeholders.",
                )
            )

        if any(_OSS_PHONE_RE.search(v) for v in variants):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-personal-phone",
                    path=rel_path,
                    line=line_no,
                    message="Personal phone number detected (value redacted).",
                    fix="Remove personal phone numbers or replace with '[REDACTED_PHONE]'.",
                )
            )

        if any(_OSS_SECRET_PREFIX_RE.search(v) for v in variants):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-secret-prefix",
                    path=rel_path,
                    line=line_no,
                    message="Potential plaintext API key, token, or private key header detected (value redacted).",
                    fix="Revoke/remove the secret immediately and reference a secret manager instead.",
                )
            )

        if any(_OSS_CLOUD_DOC_TOKEN_RE.search(v) for v in variants):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-cloud-doc-token",
                    path=rel_path,
                    line=line_no,
                    message="Private cloud document URL or workspace token detected (value redacted).",
                    fix="Move private cloud workspace URLs/tokens to your local private overlay.",
                )
            )

        if any(_OSS_NDA_MARKER_RE.search(v) for v in variants):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="oss-nda-marker",
                    path=rel_path,
                    line=line_no,
                    message="Confidentiality/NDA document marker detected.",
                    fix="Remove client/confidential content; keep client files inside local private overlay only.",
                )
            )

        if norm_terms:
            lowered_variants = [v.lower() for v in variants]
            for orig_term, low_term in norm_terms:
                if any(low_term in lv for lv in lowered_variants):
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="oss-deny-term-match",
                            path=rel_path,
                            line=line_no,
                            message=(
                                f"Custom deny-list term matched ({_redact_term(orig_term)}). "
                                "Client/personal entities must never enter public OSS repos."
                            ),
                            fix=(
                                "Replace the confidential entity with a generic abstract placeholder "
                                "or move this file to your local private overlay."
                            ),
                        )
                    )
                    break

    return findings


def _is_forbidden_filename(name: str) -> bool:
    low = name.lower()
    if low in FORBIDDEN_FILE_NAMES:
        return True
    if low.startswith(".env."):
        return True
    return any(low.endswith(sfx) for sfx in FORBIDDEN_PUBLIC_SUFFIXES)


def _walk_full_repo_strict_oss(
    repo_root: Path,
) -> tuple[list[tuple[str, Path]], list[dict[str, Any]]]:
    """Recursively audit the ENTIRE repository tree under --strict-oss.

    - Enforces top-level directory allowlist.
    - Blocks forbidden directory names & file suffixes at ANY depth.
    - Rejects any escaping symlink at ANY depth.
    - Returns every regular file in the tree for full-repo leak scanning.
    """
    all_regular_files: list[tuple[str, Path]] = []
    findings: list[dict[str, Any]] = []
    repo_resolved = repo_root.resolve()

    for dirpath, dirnames, filenames in os.walk(repo_root, followlinks=False):
        current = Path(dirpath)
        is_root = current == repo_root

        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in SKIP_DIRNAMES:
                continue
            dpath = current / dname
            rel = dpath.relative_to(repo_root).as_posix()

            if dpath.is_symlink():
                if not is_within_dir(dpath, repo_resolved):
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="repo-symlink-escape",
                            path=rel,
                            line=1,
                            message=f"Directory symlink '{rel}' resolves outside repository root.",
                            fix="Remove symlinks pointing outside the repository.",
                        )
                    )
                continue

            if dname.lower() in FORBIDDEN_DIR_NAMES:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="oss-disallowed-path",
                        path=rel,
                        line=1,
                        message=(
                            f"Disallowed private/data directory '{rel}/' found inside public OSS repo."
                        ),
                        fix=(
                            f"Remove '{rel}/' from the public repository and keep private overlays "
                            "or client data strictly outside the public tree."
                        ),
                    )
                )
                continue

            if is_root and dname not in ALLOWED_PUBLIC_TOP_DIRS:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="oss-disallowed-path",
                        path=rel,
                        line=1,
                        message=(
                            f"Top-level directory '{rel}/' is not in the public OSS structural allowlist."
                        ),
                        fix=(
                            "Move methodology assets into core/, packs/, docs/, schemas/, or keep "
                            "private workspace directories outside the public repo."
                        ),
                    )
                )
                continue

            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname in SKIP_FILENAMES or fname.endswith(".pyc"):
                continue
            fpath = current / fname
            rel = fpath.relative_to(repo_root).as_posix()

            if fpath.is_symlink():
                if not is_within_dir(fpath, repo_resolved):
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="repo-symlink-escape",
                            path=rel,
                            line=1,
                            message=f"Symlink '{rel}' resolves outside repository root.",
                            fix="Replace escaping symlink with a regular file stored inside the repository.",
                        )
                    )
                    continue
                if not fpath.exists():
                    continue

            if _is_forbidden_filename(fname):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="oss-disallowed-path",
                        path=rel,
                        line=1,
                        message=(
                            f"Disallowed private/data/key file '{rel}' found inside public OSS repo."
                        ),
                        fix=(
                            f"Remove '{rel}' from the public repository; keep raw data, env files, "
                            "and keys strictly local."
                        ),
                    )
                )
                continue

            if fpath.is_file():
                all_regular_files.append((rel, fpath))

    return all_regular_files, findings


def _walk_tree_safe(
    base_dir: Path,
    repo_root: Path,
    asset_root: Path,
    source_label: str,
    collect_agents: bool,
) -> tuple[list[tuple[str, str, Path, str]], list[tuple[str, Path, str]], list[dict[str, Any]]]:
    scanned: list[tuple[str, str, Path, str]] = []
    agents: list[tuple[str, Path, str]] = []
    sym_findings: list[dict[str, Any]] = []
    repo_resolved = repo_root.resolve()

    if base_dir.is_symlink():
        if not is_within_dir(base_dir, repo_resolved):
            rel = base_dir.relative_to(repo_root).as_posix()
            sym_findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="repo-symlink-escape",
                    path=rel,
                    line=1,
                    message=f"Directory symlink '{rel}' resolves outside repository root.",
                    fix="Replace escaping symlink with a real directory inside the repository.",
                )
            )
        return scanned, agents, sym_findings

    if not base_dir.is_dir():
        return scanned, agents, sym_findings

    for dirpath, dirnames, filenames in os.walk(base_dir, followlinks=False):
        current = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in SKIP_DIRNAMES:
                continue
            dpath = current / dname
            if dpath.is_symlink():
                rel = dpath.relative_to(repo_root).as_posix()
                if not is_within_dir(dpath, repo_resolved):
                    sym_findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="repo-symlink-escape",
                            path=rel,
                            line=1,
                            message=f"Directory symlink '{rel}' resolves outside repository root.",
                            fix="Remove symlinks pointing outside the repository.",
                        )
                    )
                continue
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            if fname in SKIP_FILENAMES or fname.endswith(".pyc"):
                continue
            fpath = current / fname
            repo_rel = fpath.relative_to(repo_root).as_posix()
            try:
                asset_rel = fpath.relative_to(asset_root).as_posix()
            except ValueError:
                asset_rel = repo_rel

            if fpath.is_symlink():
                if not is_within_dir(fpath, repo_resolved):
                    sym_findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="repo-symlink-escape",
                            path=repo_rel,
                            line=1,
                            message=f"Symlink '{repo_rel}' resolves outside repository root.",
                            fix="Replace escaping symlink with a file stored inside the repository.",
                        )
                    )
                    continue
                if not fpath.exists():
                    continue

            if fpath.is_file():
                scanned.append((repo_rel, asset_rel, fpath, source_label))
                if collect_agents and fpath.suffix.lower() == ".md":
                    agents.append((repo_rel, fpath, source_label))

    return scanned, agents, sym_findings


def _collect_repo_files(
    repo_root: Path,
    source_label: str,
) -> tuple[list[tuple[str, str, Path, str]], list[tuple[str, Path, str]], list[dict[str, Any]]]:
    """Walk managed asset directories (core + packs) without following escaping symlinks."""
    scanned_files: list[tuple[str, str, Path, str]] = []
    agent_files: list[tuple[str, Path, str]] = []
    symlink_findings: list[dict[str, Any]] = []

    repo_resolved = repo_root.resolve()
    asset_root = resolve_asset_root(repo_root)

    manifest_file = repo_root / "atoms.manifest.json"
    if manifest_file.is_symlink():
        if not is_within_dir(manifest_file, repo_resolved):
            symlink_findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="repo-symlink-escape",
                    path="atoms.manifest.json",
                    line=1,
                    message="Symlink 'atoms.manifest.json' resolves outside repository root.",
                    fix="Replace escaping symlink with a regular file inside the repository.",
                )
            )
    elif manifest_file.is_file():
        scanned_files.append(("atoms.manifest.json", "atoms.manifest.json", manifest_file, source_label))

    for category in MANAGED_CATEGORIES:
        sc, ag, sf = _walk_tree_safe(
            asset_root / category,
            repo_root=repo_root,
            asset_root=asset_root,
            source_label=source_label,
            collect_agents=(category == "agents"),
        )
        scanned_files.extend(sc)
        agent_files.extend(ag)
        symlink_findings.extend(sf)

    # Packs directory (check symlinks on packs/ and every pack dir/file too!)
    packs_dir = repo_root / "packs"
    if packs_dir.is_symlink():
        if not is_within_dir(packs_dir, repo_resolved):
            symlink_findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="repo-symlink-escape",
                    path="packs",
                    line=1,
                    message="Directory symlink 'packs' resolves outside repository root.",
                    fix="Replace escaping symlink with a real directory inside the repository.",
                )
            )
    elif packs_dir.is_dir():
        for pack_dir in sorted(packs_dir.iterdir()):
            if pack_dir.is_symlink():
                rel = pack_dir.relative_to(repo_root).as_posix()
                if not is_within_dir(pack_dir, repo_resolved):
                    symlink_findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="repo-symlink-escape",
                            path=rel,
                            line=1,
                            message=f"Pack symlink '{rel}' resolves outside repository root.",
                            fix="Replace escaping pack symlink with a real directory inside the repository.",
                        )
                    )
                continue
            if not pack_dir.is_dir():
                continue
            pack_label = f"pack:{pack_dir.name}"
            for meta_name in ("pack.json", "README.md", "README.zh-CN.md"):
                mp = pack_dir / meta_name
                rel = mp.relative_to(repo_root).as_posix()
                if mp.is_symlink():
                    if not is_within_dir(mp, repo_resolved):
                        symlink_findings.append(
                            _make_finding(
                                severity="ERROR",
                                rule="repo-symlink-escape",
                                path=rel,
                                line=1,
                                message=f"Symlink '{rel}' resolves outside repository root.",
                                fix="Replace escaping symlink with a regular file inside the repository.",
                            )
                        )
                    continue
                if mp.is_file():
                    scanned_files.append((rel, rel, mp, pack_label))
            for category in MANAGED_CATEGORIES:
                sc, ag, sf = _walk_tree_safe(
                    pack_dir / category,
                    repo_root=repo_root,
                    asset_root=pack_dir,
                    source_label=pack_label,
                    collect_agents=(category == "agents"),
                )
                scanned_files.extend(sc)
                agent_files.extend(ag)
                symlink_findings.extend(sf)

    return scanned_files, agent_files, symlink_findings


def _validate_orthogonal_pairs(
    pairs: Any,
    known_ids: set[str],
    manifest_rel: str,
    rule_prefix: str,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    if not isinstance(pairs, list) or len(pairs) == 0:
        findings.append(
            _make_finding(
                severity="ERROR",
                rule=f"{rule_prefix}-missing-orthogonal-pairs",
                path=manifest_rel,
                line=1,
                message=f"'{manifest_rel}' must declare at least one orthogonal checks-and-balances pair.",
                fix="Add non-empty 'orthogonal_pairs' with disjoint 'producers' and 'verifiers'.",
            )
        )
        return findings

    for idx, pair in enumerate(pairs):
        if not isinstance(pair, dict):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule=f"{rule_prefix}-invalid-pair",
                    path=manifest_rel,
                    line=1,
                    message=f"orthogonal_pairs[{idx}] must be an object.",
                    fix="Provide {producers: [...], verifiers: [...], contract: '...'} for each pair.",
                )
            )
            continue

        producers = pair.get("producers")
        verifiers = pair.get("verifiers")
        contract = str(pair.get("contract", "")).strip()
        if not isinstance(producers, list) or not producers or not isinstance(verifiers, list) or not verifiers:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule=f"{rule_prefix}-invalid-pair",
                    path=manifest_rel,
                    line=1,
                    message=f"orthogonal_pairs[{idx}] must define non-empty 'producers' and 'verifiers' lists.",
                    fix="Declare explicit producer and verifier agent slugs.",
                )
            )
            continue

        prod_set = {str(x) for x in producers}
        ver_set = {str(x) for x in verifiers}
        overlap = sorted(prod_set.intersection(ver_set))
        if overlap:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule=f"{rule_prefix}-self-verification",
                    path=manifest_rel,
                    line=1,
                    message=(
                        f"orthogonal_pairs[{idx}] violates independent verification: "
                        f"{overlap} appear in both producers and verifiers."
                    ),
                    fix="Ensure producers and verifiers are strictly disjoint.",
                )
            )

        if not contract:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule=f"{rule_prefix}-missing-contract",
                    path=manifest_rel,
                    line=1,
                    message=f"orthogonal_pairs[{idx}] is missing a 'contract' description.",
                    fix="Add a concise 'contract' string explaining the handoff/veto boundary.",
                )
            )

        for slug in sorted(prod_set | ver_set):
            if slug.endswith("-*"):
                continue
            if slug not in known_ids:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule=f"{rule_prefix}-unknown-pair-agent",
                        path=manifest_rel,
                        line=1,
                        message=f"orthogonal_pairs[{idx}] references unknown agent '{slug}'.",
                        fix=f"Add agent '{slug}.md' or fix the slug in '{manifest_rel}'.",
                    )
                )
    return findings


_SKILL_SLUG_RE = re.compile(r"^[a-z][a-z0-9-]{0,63}$")
_SHA256_HEX_RE = re.compile(r"^[0-9a-f]{64}$")


def _path_has_symlink(root: Path, rel_parts: tuple[str, ...]) -> bool:
    cur = root
    for part in rel_parts:
        cur = cur / part
        if cur.is_symlink():
            return True
    return False


def _validate_skill_bindings(
    skill_bindings: Any,
    core_dir: Path,
    valid_agent_ids: set[str],
    manifest_rel: str,
    rule_prefix: str,
    pack_dir: Path | None = None,
) -> list[dict[str, Any]]:
    """Validate skill_bindings keys (valid slug + SKILL.md exists) and target agents."""
    findings: list[dict[str, Any]] = []
    if not isinstance(skill_bindings, dict):
        findings.append(
            _make_finding(
                severity="ERROR",
                rule=f"{rule_prefix}-skill-binding-invalid",
                path=manifest_rel,
                line=1,
                message=f"'{manifest_rel}' field 'skill_bindings' must be a JSON object mapping skill slug -> agent slug list.",
                fix="Format skill_bindings as {\"<skill-slug>\": [\"<agent-slug>\"]}.",
            )
        )
        return findings

    for raw_skill, raw_targets in sorted(skill_bindings.items(), key=lambda kv: str(kv[0])):
        skill = str(raw_skill)
        if not _SKILL_SLUG_RE.match(skill):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule=f"{rule_prefix}-skill-binding-invalid-slug",
                    path=manifest_rel,
                    line=1,
                    message=f"skill_bindings key '{skill}' is not a valid lowercase kebab-case skill slug.",
                    fix="Use a slug matching ^[a-z][a-z0-9-]{0,63}$ with no slashes or '..'.",
                )
            )
        else:
            candidates: list[tuple[str, ...]] = []
            if pack_dir is not None:
                pack_rel = pack_dir.relative_to(core_dir).parts
                candidates.append((*pack_rel, "skills", skill, "SKILL.md"))
            candidates.append(("core", "skills", skill, "SKILL.md"))

            found_valid = False
            found_symlink = False
            for parts in candidates:
                if _path_has_symlink(core_dir, parts):
                    found_symlink = True
                    continue
                target = core_dir.joinpath(*parts)
                if target.is_file() and is_within_dir(target, core_dir.resolve()):
                    found_valid = True
                    break

            if found_symlink and not found_valid:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule=f"{rule_prefix}-skill-binding-symlink",
                        path=manifest_rel,
                        line=1,
                        message=f"skill_bindings entry '{skill}' resolves through a symlink.",
                        fix=f"Replace symlinks under 'core/skills/{skill}/' with regular files and directories.",
                    )
                )
            elif not found_valid:
                expected_loc = (
                    f"{pack_dir.relative_to(core_dir).as_posix()}/skills/{skill}/SKILL.md or core/skills/{skill}/SKILL.md"
                    if pack_dir is not None
                    else f"core/skills/{skill}/SKILL.md"
                )
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule=f"{rule_prefix}-skill-binding-missing-skill",
                        path=manifest_rel,
                        line=1,
                        message=f"skill_bindings references missing skill '{skill}' (expected {expected_loc}).",
                        fix=f"Create '{expected_loc}' or remove '{skill}' from skill_bindings in '{manifest_rel}'.",
                    )
                )

        if not isinstance(raw_targets, list):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule=f"{rule_prefix}-skill-binding-invalid",
                    path=manifest_rel,
                    line=1,
                    message=f"skill_bindings['{skill}'] must be a list of agent slugs.",
                    fix=f"Set skill_bindings['{skill}'] to a list of existing agent slugs.",
                )
            )
            continue

        for target_agent in raw_targets:
            if not isinstance(target_agent, str) or not target_agent:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule=f"{rule_prefix}-skill-binding-invalid",
                        path=manifest_rel,
                        line=1,
                        message=f"skill_bindings['{skill}'] contains an invalid non-string or empty agent slug.",
                        fix="Use non-empty string agent slugs matching core/agents/*.md or packs/*/agents/*.md.",
                    )
                )
                continue
            if target_agent not in valid_agent_ids:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule=f"{rule_prefix}-skill-binding-unknown-agent",
                        path=manifest_rel,
                        line=1,
                        message=(
                            f"skill_bindings['{skill}'] targets unknown agent '{target_agent}' "
                            "(not found in core/agents/*.md or packs/*/agents/*.md)."
                        ),
                        fix=f"Add '{target_agent}.md' or remove '{target_agent}' from skill_bindings['{skill}'].",
                    )
                )
    return findings


def _validate_indexed_skills(
    existing_index: Any,
    core_dir: Path,
) -> list[dict[str, Any]]:
    """Verify every indexed skill file path has no symlinks, no '..', no '__pycache__', and matching SHA-256."""
    findings: list[dict[str, Any]] = []
    if not isinstance(existing_index, dict) or "skills" not in existing_index:
        return findings

    skills = existing_index.get("skills")
    if not isinstance(skills, list):
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="index-invalid-skills",
                path="index.json",
                line=1,
                message="index.json field 'skills' must be a list.",
                fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
            )
        )
        return findings

    core_resolved = core_dir.resolve()
    for s_idx, skill_entry in enumerate(skills):
        if not isinstance(skill_entry, dict):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="index-invalid-skills",
                    path="index.json",
                    line=1,
                    message=f"index.json skills[{s_idx}] must be an object.",
                    fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
                )
            )
            continue

        files = skill_entry.get("files", [])
        if not isinstance(files, list):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="index-invalid-skills",
                    path="index.json",
                    line=1,
                    message=f"index.json skills[{s_idx}].files must be a list.",
                    fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
                )
            )
            continue

        for f_idx, file_entry in enumerate(files):
            if not isinstance(file_entry, dict):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-invalid-skills",
                        path="index.json",
                        line=1,
                        message=f"index.json skills[{s_idx}].files[{f_idx}] must be an object.",
                        fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
                    )
                )
                continue

            rel_path = file_entry.get("path")
            sha_val = file_entry.get("sha256")
            if not isinstance(rel_path, str) or not rel_path or "\\" in rel_path or rel_path.startswith("/"):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-invalid-path",
                        path="index.json",
                        line=1,
                        message=f"Invalid indexed skill file path: {rel_path!r}.",
                        fix="Regenerate index.json with safe repo-relative POSIX paths.",
                    )
                )
                continue

            parts = PurePosixPath(rel_path).parts
            if not parts or any(p in ("", ".", "..") for p in parts):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-invalid-path",
                        path=rel_path,
                        line=1,
                        message=f"Indexed skill file path contains disallowed traversal segment: '{rel_path}'.",
                        fix="Remove path traversal segments and regenerate index.json.",
                    )
                )
                continue

            if "__pycache__" in parts:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-pycache",
                        path=rel_path,
                        line=1,
                        message=f"Indexed skill file path must not reference __pycache__: '{rel_path}'.",
                        fix="Exclude __pycache__/ artifacts and regenerate index.json.",
                    )
                )
                continue

            sha_valid = isinstance(sha_val, str) and bool(_SHA256_HEX_RE.match(sha_val))
            if not sha_valid:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-invalid-hash",
                        path=rel_path,
                        line=1,
                        message=f"Indexed skill file '{rel_path}' has invalid sha256 value (expected 64 lowercase hex chars).",
                        fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
                    )
                )

            if _path_has_symlink(core_dir, parts):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-symlink",
                        path=rel_path,
                        line=1,
                        message=f"Indexed skill file path traverses or targets a symlink: '{rel_path}'.",
                        fix="Replace symlinks with regular files inside the repository and regenerate index.json.",
                    )
                )
                continue

            abs_target = core_dir.joinpath(*parts)
            if not is_within_dir(abs_target, core_resolved):
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-invalid-path",
                        path=rel_path,
                        line=1,
                        message=f"Indexed skill file path escapes repository root: '{rel_path}'.",
                        fix="Keep all indexed skill files strictly inside the repository.",
                    )
                )
                continue

            if not abs_target.is_file():
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-skill-file-missing",
                        path=rel_path,
                        line=1,
                        message=f"Indexed skill file does not exist on disk: '{rel_path}'.",
                        fix="Restore the missing file or regenerate index.json.",
                    )
                )
                continue

            if sha_valid:
                disk_sha = hashlib.sha256(abs_target.read_bytes()).hexdigest()
                if disk_sha != sha_val:
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="index-skill-hash-mismatch",
                            path=rel_path,
                            line=1,
                            message=(
                                f"Indexed skill file '{rel_path}' sha256 mismatch "
                                f"(index={sha_val[:16]}..., disk={disk_sha[:16]}...)."
                            ),
                            fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
                        )
                    )

    return findings


def _validate_packs_and_manifests(
    core_dir: Path,
    core_agent_ids: set[str],
    pack_agent_ids: set[str] | None = None,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    packs_dir = core_dir / "packs"
    all_pack_agents: set[str] = set(pack_agent_ids or set())

    if packs_dir.is_dir() and not packs_dir.is_symlink():
        for pack_dir in sorted(p for p in packs_dir.iterdir() if p.is_dir() and not p.is_symlink()):
            pack_name = pack_dir.name
            pack_json = pack_dir / "pack.json"
            rel_pack = f"packs/{pack_name}/pack.json"
            if not pack_json.is_file() or pack_json.is_symlink():
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="pack-manifest-missing",
                        path=rel_pack,
                        line=1,
                        message=f"Pack '{pack_name}' is missing required regular file 'pack.json'.",
                        fix=f"Create '{rel_pack}' conforming to schemas/pack.schema.json.",
                    )
                )
                continue

            try:
                raw = json.loads(pack_json.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="pack-manifest-invalid",
                        path=rel_pack,
                        line=1,
                        message=f"Invalid JSON in '{rel_pack}': {exc}",
                        fix="Fix JSON syntax in pack.json.",
                    )
                )
                continue

            if not isinstance(raw, dict) or raw.get("schema_version") != 1:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="pack-manifest-invalid",
                        path=rel_pack,
                        line=1,
                        message=f"'{rel_pack}' must be an object with schema_version=1.",
                        fix="Set schema_version: 1 in pack.json.",
                    )
                )
                continue

            if raw.get("name") != pack_name:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="pack-manifest-invalid",
                        path=rel_pack,
                        line=1,
                        message=f"pack.json name {raw.get('name')!r} does not match directory '{pack_name}'.",
                        fix=f"Set \"name\": \"{pack_name}\" in '{rel_pack}'.",
                    )
                )

            disk_agents = (
                {
                    p.stem
                    for p in (pack_dir / "agents").glob("*.md")
                    if p.is_file() and not p.is_symlink()
                }
                if (pack_dir / "agents").is_dir()
                else set()
            )
            declared_agents = raw.get("agents", [])
            if not isinstance(declared_agents, list) or not declared_agents:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="pack-manifest-invalid",
                        path=rel_pack,
                        line=1,
                        message=f"'{rel_pack}' must list non-empty 'agents'.",
                        fix="List all pack agent slugs in pack.json 'agents'.",
                    )
                )
            else:
                decl_set = {str(a) for a in declared_agents}
                missing_on_disk = sorted(decl_set - disk_agents)
                undeclared_on_disk = sorted(disk_agents - decl_set)
                if missing_on_disk:
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="pack-unknown-agent",
                            path=rel_pack,
                            line=1,
                            message=f"'{rel_pack}' lists missing agent files: {missing_on_disk}.",
                            fix="Create the missing agents/*.md files or remove stale entries from pack.json.",
                        )
                    )
                if undeclared_on_disk:
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="pack-undeclared-agent",
                            path=rel_pack,
                            line=1,
                            message=f"Pack '{pack_name}' has agent files missing from pack.json: {undeclared_on_disk}.",
                            fix="Add all pack agent slugs to pack.json 'agents'.",
                        )
                    )

            all_pack_agents.update(disk_agents)

            findings.extend(
                _validate_orthogonal_pairs(
                    raw.get("orthogonal_pairs"),
                    known_ids=disk_agents | core_agent_ids,
                    manifest_rel=rel_pack,
                    rule_prefix="pack",
                )
            )
            if "skill_bindings" in raw:
                findings.extend(
                    _validate_skill_bindings(
                        raw.get("skill_bindings"),
                        core_dir=core_dir,
                        valid_agent_ids=disk_agents | core_agent_ids,
                        manifest_rel=rel_pack,
                        rule_prefix="pack",
                        pack_dir=pack_dir,
                    )
                )

    core_manifest = core_dir / "core" / "manifest.json"
    if core_manifest.is_file() and not core_manifest.is_symlink():
        rel_cm = "core/manifest.json"
        try:
            cm = json.loads(core_manifest.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="core-manifest-invalid",
                    path=rel_cm,
                    line=1,
                    message=f"Invalid JSON in '{rel_cm}': {exc}",
                    fix="Fix JSON syntax in core/manifest.json.",
                )
            )
            cm = None

        if isinstance(cm, dict):
            decl_core = {str(a) for a in cm.get("agents", [])} if isinstance(cm.get("agents"), list) else set()
            if decl_core != core_agent_ids:
                missing = sorted(decl_core - core_agent_ids)
                extra = sorted(core_agent_ids - decl_core)
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="core-manifest-drift",
                        path=rel_cm,
                        line=1,
                        message=(
                            f"core/manifest.json agents drift from core/agents/*.md "
                            f"(missing_on_disk={missing}, undeclared={extra})."
                        ),
                        fix="Synchronize core/manifest.json 'agents' with core/agents/*.md.",
                    )
                )
            findings.extend(
                _validate_orthogonal_pairs(
                    cm.get("orthogonal_pairs"),
                    known_ids=core_agent_ids,
                    manifest_rel=rel_cm,
                    rule_prefix="core",
                )
            )
            if "skill_bindings" in cm:
                findings.extend(
                    _validate_skill_bindings(
                        cm.get("skill_bindings"),
                        core_dir=core_dir,
                        valid_agent_ids=core_agent_ids | all_pack_agents,
                        manifest_rel=rel_cm,
                        rule_prefix="core",
                        pack_dir=None,
                    )
                )

    index_path = core_dir / "index.json"
    if index_path.is_file() and not index_path.is_symlink():
        try:
            existing_index = json.loads(index_path.read_text(encoding="utf-8"))
            findings.extend(_validate_indexed_skills(existing_index, core_dir))
            expected_index = compute_repo_index(core_dir)
            if existing_index != expected_index:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="index-out-of-sync",
                        path="index.json",
                        line=1,
                        message="Root index.json is out of sync with core/ and packs/*/ files.",
                        fix="Run './bin/pob-atoms build-index --core . --json' to regenerate index.json.",
                    )
                )
        except (OSError, json.JSONDecodeError) as exc:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="index-invalid",
                    path="index.json",
                    line=1,
                    message=f"Failed to parse index.json: {exc}",
                    fix="Regenerate index.json via './bin/pob-atoms build-index --core . --json'.",
                )
            )

    return findings


def _match_exception(
    exc: SafetyException,
    repo_rel: str,
    asset_rel: str,
    rule_id: str,
) -> bool:
    if exc.rule != rule_id:
        return False
    norm = exc.path.replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm in (repo_rel, asset_rel)


def run_check(
    core_dir: Path,
    overlay_dir: Path | None = None,
    strict_oss: bool = False,
    manifest: FleetManifest | None = None,
    deny_terms_path: Path | None = None,
    load_default_deny_terms: bool = True,
) -> CheckResult:
    """Execute full static safety, Antigravity budget, manifest/pack/index, symlink, and full-tree --strict-oss checks."""
    findings: list[dict[str, Any]] = []

    if not core_dir.is_dir():
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="check-missing-core",
                path=str(core_dir),
                line=1,
                message=f"Core directory does not exist: {core_dir}",
                fix="Pass a valid --core directory or configure core_repo in host config.",
            )
        )
        return CheckResult(ok=False, code=CODE_CHECK_FAILED, findings=findings, data={})

    if overlay_dir is not None and not overlay_dir.is_dir():
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="check-missing-overlay",
                path=str(overlay_dir),
                line=1,
                message=f"Overlay directory does not exist: {overlay_dir}",
                fix="Pass an existing --overlay directory or omit --overlay.",
            )
        )
        return CheckResult(ok=False, code=CODE_CHECK_FAILED, findings=findings, data={})

    deny_terms: list[str] = []
    deny_sources: list[str] = []
    full_tree_files: list[tuple[str, Path]] = []

    if strict_oss:
        if deny_terms_path is not None:
            if not deny_terms_path.is_file():
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="check-missing-deny-terms",
                        path=str(deny_terms_path),
                        line=1,
                        message=f"Specified --deny-terms file does not exist: {deny_terms_path}",
                        fix="Provide a valid deny-terms.txt path or omit --deny-terms.",
                    )
                )
                return CheckResult(ok=False, code=CODE_CHECK_FAILED, findings=findings, data={})
            deny_terms.extend(load_deny_terms(deny_terms_path))
            deny_sources.append(str(deny_terms_path))

        if load_default_deny_terms:
            default_dt = _default_deny_terms_path()
            if default_dt.is_file() and (
                deny_terms_path is None or default_dt.resolve() != deny_terms_path.resolve()
            ):
                deny_terms.extend(load_deny_terms(default_dt))
                deny_sources.append(str(default_dt))

        # P1-1: Full-tree recursive directory/suffix/symlink firewall across the ENTIRE repo
        full_tree_files, tree_findings = _walk_full_repo_strict_oss(core_dir)
        findings.extend(tree_findings)

    try:
        eff_manifest = manifest or load_merged_manifest(core_dir, overlay_dir)
    except (ValueError, OSError) as exc:
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="manifest-invalid",
                path="atoms.manifest.json",
                line=1,
                message=f"Failed to parse atoms.manifest.json: {exc}",
                fix="Fix JSON syntax and schema fields in atoms.manifest.json.",
            )
        )
        return CheckResult(ok=False, code=CODE_CHECK_FAILED, findings=findings, data={})

    if eff_manifest.default_affinity not in VALID_AFFINITIES:
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="manifest-invalid-affinity",
                path="atoms.manifest.json",
                line=1,
                message=f"Invalid default_affinity {eff_manifest.default_affinity!r}.",
                fix=f"Set default_affinity to one of {sorted(VALID_AFFINITIES)}.",
            )
        )

    # Collect managed asset files from core (+ packs) and optional overlay
    core_files, core_agents, core_sym_findings = _collect_repo_files(core_dir, "core")
    if not strict_oss:
        findings.extend(core_sym_findings)
    else:
        # Deduplicate symlink findings already reported by full-tree walk
        seen_sym = {(f["rule"], f["path"]) for f in findings}
        for sf in core_sym_findings:
            if (sf["rule"], sf["path"]) not in seen_sym:
                findings.append(sf)

    all_files = list(core_files)
    all_agents = list(core_agents)

    if overlay_dir is not None:
        ov_files, ov_agents, ov_sym_findings = _collect_repo_files(overlay_dir, "overlay")
        findings.extend(ov_sym_findings)
        all_files.extend(ov_files)
        all_agents.extend(ov_agents)

    exceptions = eff_manifest.reviewed_safety_exceptions
    matched_exception_indices: set[int] = set()
    mismatched_reported: set[tuple[int, str]] = set()

    files_scanned = 0
    strict_oss_scanned_rels: set[str] = set()

    # Run 15-rule safety scanner on all managed asset files
    for repo_rel, asset_rel, abs_path, _source in all_files:
        try:
            raw_bytes = abs_path.read_bytes()
        except OSError as exc:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="check-read-error",
                    path=repo_rel,
                    line=1,
                    message=f"Unable to read file: {exc}",
                    fix="Verify file permissions and path validity.",
                )
            )
            continue

        files_scanned += 1
        file_sha16 = hashlib.sha256(raw_bytes).hexdigest()[:16]

        try:
            text = raw_bytes.decode("utf-8")
        except UnicodeDecodeError:
            continue

        raw_safety = _scan_text_safety(text, repo_rel)
        if repo_rel == "atoms.manifest.json":
            raw_safety = [f for f in raw_safety if f["rule"] != "safety-unreviewed-autorun"]

        for finding in raw_safety:
            rule_id = finding["rule"]
            suppressed = False
            for idx, exc_entry in enumerate(exceptions):
                if _match_exception(exc_entry, repo_rel, asset_rel, rule_id):
                    matched_exception_indices.add(idx)
                    if len(exc_entry.sha256) >= 16 and file_sha16 == exc_entry.sha256[:16]:
                        suppressed = True
                        break
                    key = (idx, repo_rel)
                    if key not in mismatched_reported:
                        mismatched_reported.add(key)
                        findings.append(
                            _make_finding(
                                severity="ERROR",
                                rule="safety-exception-hash-mismatch",
                                path=repo_rel,
                                line=finding["line"],
                                message=(
                                    f"Pinned safety exception for rule '{rule_id}' has SHA-256 "
                                    f"'{exc_entry.sha256}' but current file hash is '{file_sha16}'."
                                ),
                                fix=(
                                    f"Re-audit '{repo_rel}' and update reviewed_safety_exceptions "
                                    f"sha256 to '{file_sha16}' if still safe."
                                ),
                            )
                        )
            if not suppressed:
                findings.append(finding)

        if strict_oss:
            strict_oss_scanned_rels.add(repo_rel)
            findings.extend(_scan_strict_oss(text, repo_rel, deny_terms=deny_terms))

    # P1-1: Under --strict-oss, scan EVERY remaining UTF-8 text file in the entire repo
    if strict_oss:
        for repo_rel, abs_path in full_tree_files:
            if repo_rel in strict_oss_scanned_rels:
                continue
            try:
                raw_bytes = abs_path.read_bytes()
            except OSError:
                continue
            files_scanned += 1
            try:
                text = raw_bytes.decode("utf-8")
            except UnicodeDecodeError:
                continue
            findings.extend(_scan_invisible_unicode(text, repo_rel))
            findings.extend(_scan_strict_oss(text, repo_rel, deny_terms=deny_terms))

    # Flag stale unused reviewed_safety_exceptions
    for idx, exc_entry in enumerate(exceptions):
        if idx not in matched_exception_indices:
            findings.append(
                _make_finding(
                    severity="WARN",
                    rule="safety-stale-exception",
                    path=exc_entry.path or "atoms.manifest.json",
                    line=1,
                    message=(
                        f"Stale unused reviewed_safety_exceptions entry for "
                        f"path={exc_entry.path!r}, rule={exc_entry.rule!r}."
                    ),
                    fix="Remove unused entries from reviewed_safety_exceptions in atoms.manifest.json.",
                )
            )

    # Antigravity frontmatter & <subagents> budget gate
    ag_report = check_antigravity_agents(all_agents, budgets=eff_manifest.budgets)
    findings.extend(ag_report.findings)

    # Enforce 9-prefix naming under --strict-oss
    if strict_oss:
        for meta in ag_report.agents:
            prefix = meta.name.split("-", 1)[0] if "-" in meta.name else ""
            if prefix not in VALID_9_PREFIXES or "-" not in meta.name:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="oss-invalid-9prefix",
                        path=meta.rel_path,
                        line=2,
                        message=(
                            f"Agent slug '{meta.name}' does not follow the 9-prefix grammar "
                            f"{list(VALID_9_PREFIXES)}."
                        ),
                        fix=(
                            f"Rename '{meta.name}' to start with one of "
                            f"{', '.join(p + '-*' for p in VALID_9_PREFIXES)}."
                        ),
                    )
                )

    core_only_ids = {abs_path.stem for _rel, abs_path, src in core_agents if src == "core"}
    pack_only_ids = {abs_path.stem for _rel, abs_path, src in core_agents if src.startswith("pack:")}
    findings.extend(
        _validate_packs_and_manifests(
            core_dir,
            core_agent_ids=core_only_ids,
            pack_agent_ids=pack_only_ids,
        )
    )

    known_agent_ids: set[str] = set()
    for meta in ag_report.agents:
        known_agent_ids.add(meta.agent_id)
        known_agent_ids.add(meta.name)
    for _repo_rel, abs_path, _src in all_agents:
        known_agent_ids.add(abs_path.stem)

    for agent_id, affinity in sorted(eff_manifest.agent_affinity.items()):
        if agent_id not in known_agent_ids:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="manifest-unknown-agent-affinity",
                    path="atoms.manifest.json",
                    line=1,
                    message=f"agent_affinity references unknown agent ID '{agent_id}'.",
                    fix=(
                        f"Add 'agents/{agent_id}.md' or remove '{agent_id}' from "
                        "agent_affinity in atoms.manifest.json."
                    ),
                )
            )
        if affinity not in VALID_AFFINITIES:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="manifest-invalid-affinity",
                    path="atoms.manifest.json",
                    line=1,
                    message=f"Invalid affinity {affinity!r} for agent '{agent_id}'.",
                    fix=f"Set affinity for '{agent_id}' to one of {sorted(VALID_AFFINITIES)}.",
                )
            )

    error_count = sum(1 for f in findings if f["severity"] == "ERROR")
    warn_count = sum(1 for f in findings if f["severity"] == "WARN")
    ok = error_count == 0

    data = {
        "files_scanned": files_scanned,
        "strict_oss": strict_oss,
        "deny_terms_loaded": len(deny_terms),
        "deny_term_sources": deny_sources,
        "error_count": error_count,
        "warn_count": warn_count,
        "budget": ag_report.to_dict(),
    }
    return CheckResult(
        ok=ok,
        code=CODE_OK if ok else CODE_CHECK_FAILED,
        findings=findings,
        data=data,
    )
