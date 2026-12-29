#!/usr/bin/env python3
"""Deterministic product-boundary and anti-overdesign auditor (Python 3 stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path, PurePosixPath
from typing import Any

VERSION = "1.0.0"

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_VIOLATION = 2

DEFAULT_IGNORE_DIRS = frozenset(
    {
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
        "_archive",
    }
)

MANIFEST_FILENAMES = frozenset(
    {
        "Cargo.toml",
        "Package.swift",
        "package.json",
        "pyproject.toml",
    }
)

DEPENDENCY_SCAN_FILENAMES = frozenset(
    {
        "Cargo.toml",
        "Package.swift",
        "package.json",
        "pyproject.toml",
        "Podfile",
        "go.mod",
        "build.gradle",
        "build.gradle.kts",
    }
)

SOURCE_TEXT_EXTENSIONS = frozenset(
    {
        ".rs",
        ".swift",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".py",
        ".go",
        ".kt",
        ".java",
        ".c",
        ".h",
        ".cc",
        ".cpp",
        ".m",
        ".mm",
        ".rb",
        ".sh",
        ".toml",
        ".json",
        ".yaml",
        ".yml",
        ".plist",
        ".xml",
        ".gradle",
        ".kts",
    }
)

NANNY_SCAN_EXTENSIONS = frozenset(
    {
        ".rs",
        ".swift",
        ".ts",
        ".tsx",
        ".js",
        ".jsx",
        ".mjs",
        ".cjs",
        ".py",
        ".go",
        ".kt",
        ".java",
        ".rb",
        ".json",
        ".toml",
        ".yaml",
        ".yml",
    }
)

# Check 2: Sensitive OS permissions & entitlements
APPLE_USAGE_PERMISSIONS = (
    "NSMicrophoneUsageDescription",
    "NSCameraUsageDescription",
    "NSSpeechRecognitionUsageDescription",
    "NSLocationWhenInUseUsageDescription",
    "NSLocationAlwaysUsageDescription",
    "NSLocationAlwaysAndWhenInUseUsageDescription",
    "NSLocationUsageDescription",
    "NSContactsUsageDescription",
    "NSCalendarsUsageDescription",
    "NSRemindersUsageDescription",
    "NSPhotoLibraryUsageDescription",
    "NSPhotoLibraryAddUsageDescription",
    "NSBluetoothAlwaysUsageDescription",
    "NSBluetoothPeripheralUsageDescription",
    "NSHealthShareUsageDescription",
    "NSHealthUpdateUsageDescription",
    "NSScreenCaptureUsageDescription",
    "NSAppleEventsUsageDescription",
    "NSLocalNetworkUsageDescription",
    "NSMotionUsageDescription",
    "NSFaceIDUsageDescription",
    "NSUserTrackingUsageDescription",
)

APPLE_SENSITIVE_ENTITLEMENTS = (
    "com.apple.security.device.audio-input",
    "com.apple.security.device.microphone",
    "com.apple.security.device.camera",
    "com.apple.security.personal-information.location",
    "com.apple.security.personal-information.addressbook",
    "com.apple.security.personal-information.calendars",
    "com.apple.security.personal-information.photos-library",
    "com.apple.security.automation.apple-events",
    "com.apple.security.temporary-exception.mach-lookup.global-name",
    "com.apple.security.cs.disable-library-validation",
    "com.apple.security.cs.allow-unsigned-executable-memory",
)

ANDROID_SENSITIVE_PERMISSIONS = (
    "android.permission.RECORD_AUDIO",
    "android.permission.CAMERA",
    "android.permission.ACCESS_FINE_LOCATION",
    "android.permission.ACCESS_COARSE_LOCATION",
    "android.permission.ACCESS_BACKGROUND_LOCATION",
    "android.permission.READ_CONTACTS",
    "android.permission.WRITE_CONTACTS",
    "android.permission.READ_CALL_LOG",
    "android.permission.READ_SMS",
    "android.permission.SEND_SMS",
    "android.permission.READ_EXTERNAL_STORAGE",
    "android.permission.WRITE_EXTERNAL_STORAGE",
    "android.permission.MANAGE_EXTERNAL_STORAGE",
    "android.permission.SYSTEM_ALERT_WINDOW",
    "android.permission.BIND_ACCESSIBILITY_SERVICE",
    "android.permission.REQUEST_INSTALL_PACKAGES",
    "android.permission.BLUETOOTH_CONNECT",
    "android.permission.BLUETOOTH_SCAN",
    "android.permission.BODY_SENSORS",
    "android.permission.READ_CALENDAR",
)

_APPLE_PERM_RE = re.compile(
    r"(?<![A-Za-z0-9_])(?:INFOPLIST_KEY_)?("
    + "|".join(re.escape(p) for p in APPLE_USAGE_PERMISSIONS)
    + r")(?![A-Za-z0-9_])"
)
_APPLE_ENT_RE = re.compile(
    r"(" + "|".join(re.escape(e) for e in APPLE_SENSITIVE_ENTITLEMENTS) + r")"
)
_ANDROID_PERM_RE = re.compile(
    r"\b(" + "|".join(re.escape(p) for p in ANDROID_SENSITIVE_PERMISSIONS) + r")\b"
)

# Check 3: Embedded ML / model weights
MODEL_BUNDLE_DIR_SUFFIXES = (".mlpackage", ".mlmodelc")
ALWAYS_MODEL_FILE_SUFFIXES = frozenset(
    {
        ".mlmodel",
        ".onnx",
        ".gguf",
        ".tflite",
        ".safetensors",
        ".ggml",
        ".pt",
        ".pth",
        ".ckpt",
    }
)
_MODEL_BIN_NAME_RE = re.compile(
    r"(?:model|weight|whisper|ggml|llama|bert|embed|silero|vad|encoder|decoder|checkpoint|quant|tokenizer)",
    re.IGNORECASE,
)

# Check 4: Duplicate protocol / host nanny-layer shell denylist heuristics
SHELL_DENYLIST_SIGNATURES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("rm -rf", re.compile(r"\brm\s+-[A-Za-z]*r[A-Za-z]*f|\brm\s+-[A-Za-z]*f[A-Za-z]*r", re.IGNORECASE)),
    ("sudo", re.compile(r"""['"`\s(^]sudo\b""", re.IGNORECASE)),
    ("mkfs", re.compile(r"\bmkfs(?:\.[a-z0-9]+)?\b", re.IGNORECASE)),
    ("dd if=", re.compile(r"\bdd\s+if=", re.IGNORECASE)),
    ("chmod 777", re.compile(r"\bchmod\s+(?:-R\s+)?(?:0?777|a\+rwx)\b", re.IGNORECASE)),
    ("chown", re.compile(r"""['"`\s(^]chown\b""", re.IGNORECASE)),
    ("pipe_fetch_shell_1", re.compile(r"\b" + "cu" + "rl" + r"\b[^\n]{0,60}\|\s*(?:ba)?" + "sh\b", re.IGNORECASE)),
    ("pipe_fetch_shell_2", re.compile(r"\b" + "wg" + "et" + r"\b[^\n]{0,60}\|\s*(?:ba)?" + "sh\b", re.IGNORECASE)),
    ("shutdown", re.compile(r"""['"`\s(^]shutdown\b""", re.IGNORECASE)),
    ("reboot", re.compile(r"""['"`\s(^]reboot\b""", re.IGNORECASE)),
    ("kill -9", re.compile(r"\bkill\s+-9\b|\bkillall\b|\bpkill\b", re.IGNORECASE)),
    ("launchctl", re.compile(r"\blaunchctl\b", re.IGNORECASE)),
    ("systemctl", re.compile(r"\bsystemctl\b", re.IGNORECASE)),
    ("iptables", re.compile(r"\biptables\b|\bpfctl\b", re.IGNORECASE)),
    ("diskutil", re.compile(r"\bdiskutil\b|\bfdisk\b", re.IGNORECASE)),
    ("base64 -d", re.compile(r"\bbase64\s+(?:-d|--decode)\b", re.IGNORECASE)),
    ("nc -e", re.compile(r"\bnc\s+-[a-z]*e\b|\bbash\s+-i\b", re.IGNORECASE)),
    ("etc_auth_file", re.compile("/et" + r"c/(?:pass" + "wd|sha" + "dow|sudo" + r"ers)\b")),
    ("cron_or_sudoers", re.compile(r"\b" + "cron" + r"tab\b|\bvisudo\b", re.IGNORECASE)),
    ("git push --force", re.compile(r"\bgit\s+push\s+(?:--force|-f)\b", re.IGNORECASE)),
    ("drop table", re.compile(r"\bdrop\s+(?:table|database)\b|\btruncate\s+table\b", re.IGNORECASE)),
    ("fork_bomb", re.compile(r":\(\)\s*\{\s*:\|:\s*&\s*\}\s*;:")),
    ("eval_exec", re.compile(r"""['"`](?:eval|exec)\s+""", re.IGNORECASE)),
)

_NANNY_IDENTIFIER_RE = re.compile(
    r"\b(?:DENYLIST|BLOCKLIST|FORBIDDEN_COMMANDS|DANGEROUS_COMMANDS|HIGH_RISK_COMMANDS|"
    r"BLOCKED_COMMANDS|DISALLOWED_COMMANDS|UNSAFE_COMMANDS|SHELL_FIREWALL|COMMAND_FIREWALL|"
    r"COMMAND_DENYLIST|COMMAND_BLOCKLIST|DANGEROUS_PATTERNS|BLOCKED_PATTERNS|"
    r"forbidden_commands|dangerous_commands|blocked_commands|command_denylist|shell_denylist|"
    r"denyPatterns|blockedCommands|dangerousCommands|forbiddenCommands)\b"
)

# Check 1: Dependency path regexes
_TOML_PATH_RE = re.compile(r"""\bpath\s*=\s*["']([^"']+)["']""")
_PYPROJECT_FILE_URI_RE = re.compile(r"""@\s*file://([^"'\s]+)""")
_SWIFT_PKG_PATH_RE = re.compile(r'\.package\s*\([^)]*?\bpath\s*:\s*"([^"]+)"', re.DOTALL)
_BACKTICK_TOKEN_RE = re.compile(r"`([^`\n]{2,80})`")

MAX_TEXT_READ_BYTES = 2 * 1024 * 1024  # 2 MiB cap per text file
MAX_KEYWORD_HITS_PER_FILE_TERM = 3


def _is_within(target: Path, root_resolved: Path) -> bool:
    try:
        target.resolve(strict=False).relative_to(root_resolved)
        return True
    except (OSError, ValueError):
        return False


def _lexical_escapes_root(manifest_dir: Path, raw_dep_path: str, root_resolved: Path) -> tuple[bool, str]:
    """Determine if a dependency path escapes root_resolved without following symlinks on disk."""
    cleaned = raw_dep_path.strip()
    if cleaned.startswith(("file://",)):
        cleaned = cleaned[len("file://") :]
    elif cleaned.startswith(("file:", "link:", "portal:")):
        cleaned = cleaned.split(":", 1)[1]

    if not cleaned:
        return False, cleaned

    # Normalize POSIX / Windows separators
    norm_input = cleaned.replace("\\", "/")
    if norm_input.startswith("/") or re.match(r"^[A-Za-z]:/", norm_input):
        candidate = Path(os.path.normpath(norm_input))
    else:
        base_str = str(manifest_dir.resolve(strict=False))
        candidate = Path(os.path.normpath(os.path.join(base_str, norm_input)))

    try:
        candidate.relative_to(root_resolved)
        return False, cleaned
    except ValueError:
        return True, cleaned


def _parse_inline_list(raw: str) -> list[str]:
    val = raw.strip()
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[str] = []
        for part in inner.split(","):
            tok = part.strip().strip('"').strip("'").strip("`")
            if tok:
                items.append(tok)
        return items
    single = val.strip('"').strip("'").strip("`")
    return [single] if single else []


def _normalize_boundary_config(raw: dict[str, Any]) -> dict[str, list[str]]:
    keys = (
        "allowed_permissions",
        "forbidden_keywords",
        "forbidden_dependencies",
        "forbidden_paths",
        "delegate_to_upstream",
        "non_goals",
    )
    out: dict[str, list[str]] = {}
    for k in keys:
        val = raw.get(k, [])
        items: list[str] = []
        if isinstance(val, list):
            for x in val:
                s = str(x).strip()
                if s and s not in items:
                    items.append(s)
        elif isinstance(val, str) and val.strip():
            items.append(val.strip())
        out[k] = items
    return out


def parse_boundary_doc(doc_path: Path) -> dict[str, list[str]]:
    """Parse PRODUCT_BOUNDARY.md or .boundary.json into normalized boundary rules."""
    text = doc_path.read_text(encoding="utf-8", errors="replace")
    if doc_path.suffix.lower() == ".json":
        parsed = json.loads(text)
        if not isinstance(parsed, dict):
            raise ValueError("Boundary JSON document must be a top-level object.")
        return _normalize_boundary_config(parsed)

    config: dict[str, list[str]] = {
        "allowed_permissions": [],
        "forbidden_keywords": [],
        "forbidden_dependencies": [],
        "forbidden_paths": [],
        "delegate_to_upstream": [],
        "non_goals": [],
    }

    key_aliases = {
        "allowed_permissions": "allowed_permissions",
        "allow_permissions": "allowed_permissions",
        "forbidden_keywords": "forbidden_keywords",
        "forbidden_capabilities": "forbidden_keywords",
        "forbidden_dependencies": "forbidden_dependencies",
        "forbidden_deps": "forbidden_dependencies",
        "forbidden_paths": "forbidden_paths",
        "delegate_to_upstream": "delegate_to_upstream",
        "upstream_delegation": "delegate_to_upstream",
        "non_goals": "non_goals",
    }

    section_map = {
        "non-goals": "non_goals",
        "non goals": "non_goals",
        "nongoals": "non_goals",
        "allowed permissions": "allowed_permissions",
        "forbidden capabilities": "forbidden_keywords",
        "forbidden keywords": "forbidden_keywords",
        "forbidden dependencies": "forbidden_dependencies",
        "forbidden paths": "forbidden_paths",
        "delegate to upstream": "delegate_to_upstream",
        "upstream delegation": "delegate_to_upstream",
    }

    lines = text.splitlines()
    in_frontmatter = False
    in_code_fence = False
    active_list_key: str | None = None
    active_section: str | None = None

    def _add(bucket: str, value: str) -> None:
        cleaned = value.strip().strip('"').strip("'").strip("`")
        if cleaned and cleaned not in config[bucket]:
            config[bucket].append(cleaned)

    for idx, raw_line in enumerate(lines):
        stripped = raw_line.strip()
        if idx == 0 and stripped == "---":
            in_frontmatter = True
            continue
        if in_frontmatter and stripped == "---":
            in_frontmatter = False
            active_list_key = None
            continue
        if not in_frontmatter and stripped.startswith("```"):
            in_code_fence = not in_code_fence
            continue
        if in_code_fence:
            continue

        # Markdown heading changes section context
        if not in_frontmatter and stripped.startswith("#"):
            heading = stripped.lstrip("#").strip().lower()
            active_list_key = None
            active_section = None
            for sec_title, bucket in section_map.items():
                if heading == sec_title or heading.startswith(sec_title + " ") or heading.startswith(sec_title + ":"):
                    active_section = bucket
                    break
            continue

        # Indented YAML list item for active_list_key
        if active_list_key is not None and re.match(r"^\s*-\s+\S", raw_line):
            item = stripped[1:].strip()
            _add(active_list_key, item)
            continue

        # Explicit key: value line (works in frontmatter or body)
        kv_match = re.match(r"^([A-Za-z_][A-Za-z0-9_-]*)\s*:\s*(.*)$", stripped)
        if kv_match:
            k_norm = kv_match.group(1).strip().lower().replace("-", "_")
            rest = kv_match.group(2).strip()
            if k_norm in key_aliases:
                bucket = key_aliases[k_norm]
                if not rest:
                    active_list_key = bucket
                else:
                    active_list_key = None
                    for item in _parse_inline_list(rest):
                        _add(bucket, item)
                continue

        if not stripped:
            active_list_key = None
            continue

        # Markdown bullet inside recognized sections
        if not in_frontmatter and active_section is not None and stripped.startswith(("- ", "* ")):
            bullet = stripped[2:].strip()
            if not bullet:
                continue
            if active_section == "non_goals":
                _add("non_goals", bullet)
                # Extract backtick-quoted technical capability tokens for deterministic enforcement
                for tok in _BACKTICK_TOKEN_RE.findall(bullet):
                    tok_clean = tok.strip()
                    if len(tok_clean) >= 3 and " " not in tok_clean:
                        _add("forbidden_keywords", tok_clean)
            else:
                backticks = _BACKTICK_TOKEN_RE.findall(bullet)
                if backticks:
                    for tok in backticks:
                        _add(active_section, tok)
                else:
                    _add(active_section, bullet)

    return config


def discover_boundary_doc(root: Path, explicit: Path | None) -> tuple[Path | None, str | None]:
    """Locate boundary doc without following symlinks."""
    if explicit is not None:
        if explicit.is_symlink():
            return None, "Boundary document path must not be a symlink."
        if not explicit.is_file():
            return None, f"Boundary document not found: {explicit}"
        return explicit, None

    candidates = (
        root / "PRODUCT_BOUNDARY.md",
        root / "docs" / "PRODUCT_BOUNDARY.md",
        root / ".boundary.json",
    )
    for cand in candidates:
        if cand.is_symlink():
            return None, f"Auto-discovered boundary document must not be a symlink: {cand.name}"
        if cand.is_file():
            return cand, None
    return None, None


def _read_text_safe(path: Path) -> str | None:
    try:
        st = path.lstat()
        if st.st_size > MAX_TEXT_READ_BYTES:
            return None
        raw = path.read_bytes()
        if b"\x00" in raw[:4096]:
            return None
        return raw.decode("utf-8", errors="replace")
    except OSError:
        return None


# ---------------------------------------------------------------------------
# Individual Check Implementations
# ---------------------------------------------------------------------------

def _check_sibling_coupling(
    manifest_path: Path,
    rel_path: str,
    root_resolved: Path,
    findings: list[dict[str, Any]],
) -> None:
    text = _read_text_safe(manifest_path)
    if text is None:
        return

    name = manifest_path.name
    manifest_dir = manifest_path.parent

    def _record(dep_raw: str, line_no: int) -> None:
        escapes, normalized = _lexical_escapes_root(manifest_dir, dep_raw, root_resolved)
        if escapes:
            findings.append(
                {
                    "severity": "violation",
                    "check": "cross_repo_sibling_coupling",
                    "file": rel_path,
                    "line": line_no,
                    "dependency_path": normalized,
                    "message": (
                        f"Manifest dependency '{normalized}' escapes repository root (cross-repo sibling coupling)."
                    ),
                    "recommendation": (
                        "Cut the sibling path dependency; publish a versioned package or communicate across a clean protocol boundary."
                    ),
                }
            )

    if name == "package.json":
        try:
            data = json.loads(text)
        except json.JSONDecodeError:
            return
        if not isinstance(data, dict):
            return
        lines = text.splitlines()

        def _find_line(needle: str) -> int:
            for idx, ln in enumerate(lines, start=1):
                if needle in ln:
                    return idx
            return 1

        for section in ("dependencies", "devDependencies", "optionalDependencies", "peerDependencies", "overrides"):
            deps = data.get(section)
            if not isinstance(deps, dict):
                continue
            for _, spec in deps.items():
                if not isinstance(spec, str):
                    continue
                if spec.startswith(("file:", "link:", "portal:", "../", "..\\", "/")):
                    _record(spec, _find_line(spec))
        return

    if name == "Package.swift":
        # Strip // line comments while preserving line numbers
        cleaned_lines = [re.sub(r"//.*$", "", ln) for ln in text.splitlines()]
        cleaned_text = "\n".join(cleaned_lines)
        for m in _SWIFT_PKG_PATH_RE.finditer(cleaned_text):
            line_no = cleaned_text.count("\n", 0, m.start()) + 1
            _record(m.group(1), line_no)
        return

    if name in ("Cargo.toml", "pyproject.toml"):
        for idx, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if stripped.startswith("#"):
                continue
            for m in _TOML_PATH_RE.finditer(line):
                _record(m.group(1), idx)
            if name == "pyproject.toml":
                for m in _PYPROJECT_FILE_URI_RE.finditer(line):
                    _record(m.group(1), idx)


def _is_permission_allowed(perm: str, allowed: set[str]) -> bool:
    canonical = perm[len("INFOPLIST_KEY_") :] if perm.startswith("INFOPLIST_KEY_") else perm
    normalized_allowed = {
        a[len("INFOPLIST_KEY_") :] if a.startswith("INFOPLIST_KEY_") else a for a in allowed
    }
    if canonical in normalized_allowed:
        return True
    short = canonical.rsplit(".", 1)[-1]
    return short in normalized_allowed


def _check_os_permissions(
    fpath: Path,
    rel_path: str,
    allowed_permissions: set[str],
    findings: list[dict[str, Any]],
) -> None:
    fname = fpath.name
    is_plist = fname == "Info.plist" or fname.endswith("-Info.plist")
    is_project_yml = fname == "project.yml"
    is_entitlements = fname.endswith(".entitlements")
    is_android_manifest = fname == "AndroidManifest.xml"

    if not (is_plist or is_project_yml or is_entitlements or is_android_manifest):
        return

    text = _read_text_safe(fpath)
    if text is None:
        return

    lines = text.splitlines()
    seen_in_file: set[str] = set()

    if is_plist or is_project_yml:
        for idx, line in enumerate(lines, start=1):
            if is_project_yml and line.strip().startswith("#"):
                continue
            for m in _APPLE_PERM_RE.finditer(line):
                perm = m.group(1)
                if perm in seen_in_file or _is_permission_allowed(perm, allowed_permissions):
                    continue
                seen_in_file.add(perm)
                findings.append(
                    {
                        "severity": "violation",
                        "check": "os_permission_creep",
                        "file": rel_path,
                        "line": idx,
                        "permission": perm,
                        "message": f"Unapproved sensitive Apple OS permission '{perm}' declared.",
                        "recommendation": (
                            "Remove this permission if out of product scope, or explicitly allowlist it in PRODUCT_BOUNDARY.md."
                        ),
                    }
                )

    if is_entitlements:
        for idx, line in enumerate(lines, start=1):
            for m in _APPLE_ENT_RE.finditer(line):
                ent = m.group(1)
                if ent in seen_in_file or _is_permission_allowed(ent, allowed_permissions):
                    continue
                # Ignore explicitly disabled <false/> entitlements (same line or next 2 lines)
                next_window = line[m.end() :] + " " + " ".join(lines[idx : min(idx + 2, len(lines))])
                if "<false" in next_window and "<true" not in next_window:
                    continue
                seen_in_file.add(ent)
                findings.append(
                    {
                        "severity": "violation",
                        "check": "os_permission_creep",
                        "file": rel_path,
                        "line": idx,
                        "permission": ent,
                        "message": f"Unapproved sensitive Apple entitlement '{ent}' enabled.",
                        "recommendation": (
                            "Remove this entitlement if outside product scope, or explicitly justify and allowlist it in PRODUCT_BOUNDARY.md."
                        ),
                    }
                )

    if is_android_manifest:
        for idx, line in enumerate(lines, start=1):
            if "<!--" in line and "-->" in line:
                stripped_line = re.sub(r"<!--.*?-->", "", line)
            else:
                stripped_line = line
            for m in _ANDROID_PERM_RE.finditer(stripped_line):
                perm = m.group(1)
                if perm in seen_in_file or _is_permission_allowed(perm, allowed_permissions):
                    continue
                seen_in_file.add(perm)
                findings.append(
                    {
                        "severity": "violation",
                        "check": "os_permission_creep",
                        "file": rel_path,
                        "line": idx,
                        "permission": perm,
                        "message": f"Unapproved sensitive Android permission '{perm}' declared.",
                        "recommendation": (
                            "Remove this permission if outside product scope, or explicitly allowlist it in PRODUCT_BOUNDARY.md."
                        ),
                    }
                )


def _check_embedded_ml_file(
    fpath: Path,
    rel_path: str,
    min_bin_bytes: int,
    findings: list[dict[str, Any]],
) -> None:
    suffix = fpath.suffix.lower()
    try:
        size_bytes = fpath.lstat().st_size
    except OSError:
        size_bytes = 0

    if suffix in ALWAYS_MODEL_FILE_SUFFIXES:
        findings.append(
            {
                "severity": "violation",
                "check": "embedded_heavy_ml_artifact",
                "file": rel_path,
                "size_bytes": size_bytes,
                "artifact_type": suffix.lstrip("."),
                "message": f"Embedded ML model artifact '{rel_path}' ({suffix}, {size_bytes} bytes) detected in repository.",
                "recommendation": (
                    "Remove bundled ML weights from the product tree or delegate inference to an external/sibling service."
                ),
            }
        )
        return

    if suffix == ".bin" and (size_bytes >= min_bin_bytes or _MODEL_BIN_NAME_RE.search(fpath.name)):
        findings.append(
            {
                "severity": "violation",
                "check": "embedded_heavy_ml_artifact",
                "file": rel_path,
                "size_bytes": size_bytes,
                "artifact_type": "bin_weights",
                "message": (
                    f"Embedded binary model/weight artifact '{rel_path}' ({size_bytes} bytes) detected in repository."
                ),
                "recommendation": (
                    "Remove bundled model weights from the repository; fetch on demand or delegate inference to a dedicated service."
                ),
            }
        )


def _check_nanny_layer(
    fpath: Path,
    rel_path: str,
    min_nanny_tokens: int,
    delegated_upstream: list[str],
    findings: list[dict[str, Any]],
) -> None:
    if fpath.suffix.lower() not in NANNY_SCAN_EXTENSIONS:
        return
    text = _read_text_safe(fpath)
    if text is None:
        return

    matched_tokens: list[str] = []
    for label, pattern in SHELL_DENYLIST_SIGNATURES:
        if pattern.search(text):
            matched_tokens.append(label)

    has_nanny_ident = bool(_NANNY_IDENTIFIER_RE.search(text))
    soft_threshold = max(5, min_nanny_tokens - 3)

    if len(matched_tokens) >= min_nanny_tokens or (has_nanny_ident and len(matched_tokens) >= soft_threshold):
        findings.append(
            {
                "severity": "violation",
                "check": "duplicate_protocol_nanny_layer",
                "file": rel_path,
                "matched_tokens_count": len(matched_tokens),
                "sample_tokens": matched_tokens[:8],
                "has_denylist_identifier": has_nanny_ident,
                "delegated_upstream": delegated_upstream,
                "message": (
                    f"Potential duplicate protocol/host nanny-layer detected ({len(matched_tokens)} distinct shell-denylist tokens)."
                ),
                "recommendation": (
                    "Delegate command execution and safety policy to the upstream host/protocol instead of maintaining a duplicate client-side regex denylist."
                ),
            }
        )


def _check_declared_non_goals(
    fpath: Path,
    rel_path: str,
    boundary_config: dict[str, list[str]],
    findings: list[dict[str, Any]],
) -> None:
    forbidden_deps = boundary_config.get("forbidden_dependencies", [])
    forbidden_keywords = boundary_config.get("forbidden_keywords", [])

    if not forbidden_deps and not forbidden_keywords:
        return

    # 1. Dependency manifest match
    is_dep_file = fpath.name in DEPENDENCY_SCAN_FILENAMES or (
        fpath.name.startswith("requirements") and fpath.suffix == ".txt"
    )
    text = _read_text_safe(fpath)
    if text is None:
        return
    lines = text.splitlines()

    if is_dep_file and forbidden_deps:
        for dep in forbidden_deps:
            dep_re = re.compile(r"(?<![A-Za-z0-9_-])" + re.escape(dep) + r"(?![A-Za-z0-9_-])", re.IGNORECASE)
            for idx, line in enumerate(lines, start=1):
                if dep_re.search(line):
                    findings.append(
                        {
                            "severity": "violation",
                            "check": "declared_non_goal_violation",
                            "category": "forbidden_dependency",
                            "file": rel_path,
                            "line": idx,
                            "matched_term": dep,
                            "message": f"Forbidden dependency '{dep}' declared in '{rel_path}'.",
                            "recommendation": f"Remove forbidden dependency '{dep}' to honor PRODUCT_BOUNDARY non-goals.",
                        }
                    )
                    break

    # 2. Keyword / symbol match across source & config files
    if forbidden_keywords and (fpath.suffix.lower() in SOURCE_TEXT_EXTENSIONS or is_dep_file):
        for kw in forbidden_keywords:
            if len(kw) < 2:
                continue
            kw_re = re.compile(r"(?<![A-Za-z0-9_])" + re.escape(kw) + r"(?![A-Za-z0-9_])", re.IGNORECASE)
            hits = 0
            for idx, line in enumerate(lines, start=1):
                if kw_re.search(line):
                    findings.append(
                        {
                            "severity": "violation",
                            "check": "declared_non_goal_violation",
                            "category": "forbidden_keyword",
                            "file": rel_path,
                            "line": idx,
                            "matched_term": kw,
                            "message": f"Forbidden capability/non-goal term '{kw}' matched in '{rel_path}'.",
                            "recommendation": f"Cut or delegate capability '{kw}' declared as a non-goal in PRODUCT_BOUNDARY.",
                        }
                    )
                    hits += 1
                    if hits >= MAX_KEYWORD_HITS_PER_FILE_TERM:
                        break


# ---------------------------------------------------------------------------
# Main Audit Orchestrator
# ---------------------------------------------------------------------------

def run_audit(
    root: Path,
    boundary_doc_arg: Path | None = None,
    check_nanny_layers: bool = False,
    min_nanny_tokens: int = 8,
    min_bin_bytes: int = 1048576,
    extra_ignore_dirs: set[str] | None = None,
) -> tuple[dict[str, Any], int]:
    """Run all 5 deterministic product-boundary checks without mutating target files."""
    if root.is_symlink():
        return (
            {
                "status": "error",
                "skill": "product-boundary-audit",
                "version": VERSION,
                "error": "Target --root path must not be a symlink.",
                "findings": [
                    {
                        "severity": "error",
                        "check": "path_safety",
                        "file": ".",
                        "message": "Target --root path must not be a symlink.",
                    }
                ],
            },
            EXIT_ERROR,
        )

    if not root.exists() or not root.is_dir():
        return (
            {
                "status": "error",
                "skill": "product-boundary-audit",
                "version": VERSION,
                "error": f"Target --root directory does not exist: {root}",
                "findings": [
                    {
                        "severity": "error",
                        "check": "path_safety",
                        "file": ".",
                        "message": "Target --root directory does not exist or is not a directory.",
                    }
                ],
            },
            EXIT_ERROR,
        )

    root_resolved = root.resolve()
    boundary_doc_path, doc_err = discover_boundary_doc(root, boundary_doc_arg)
    if doc_err is not None:
        return (
            {
                "status": "error",
                "skill": "product-boundary-audit",
                "version": VERSION,
                "error": doc_err,
                "findings": [
                    {
                        "severity": "error",
                        "check": "path_safety",
                        "file": boundary_doc_arg.name if boundary_doc_arg else "PRODUCT_BOUNDARY.md",
                        "message": doc_err,
                    }
                ],
            },
            EXIT_ERROR,
        )

    boundary_config: dict[str, list[str]] = {
        "allowed_permissions": [],
        "forbidden_keywords": [],
        "forbidden_dependencies": [],
        "forbidden_paths": [],
        "delegate_to_upstream": [],
        "non_goals": [],
    }
    boundary_doc_rel: str | None = None
    boundary_doc_resolved: Path | None = None

    if boundary_doc_path is not None:
        try:
            boundary_config = parse_boundary_doc(boundary_doc_path)
        except (OSError, ValueError, json.JSONDecodeError) as exc:
            return (
                {
                    "status": "error",
                    "skill": "product-boundary-audit",
                    "version": VERSION,
                    "error": f"Failed to parse boundary document: {exc}",
                    "findings": [
                        {
                            "severity": "error",
                            "check": "boundary_doc_parse",
                            "file": boundary_doc_path.name,
                            "message": f"Failed to parse boundary document: {exc}",
                        }
                    ],
                },
                EXIT_ERROR,
            )
        boundary_doc_resolved = boundary_doc_path.resolve()
        try:
            boundary_doc_rel = boundary_doc_resolved.relative_to(root_resolved).as_posix()
        except ValueError:
            boundary_doc_rel = boundary_doc_path.name

    ignore_dirs = set(DEFAULT_IGNORE_DIRS)
    if extra_ignore_dirs:
        ignore_dirs.update(extra_ignore_dirs)

    allowed_permissions = set(boundary_config["allowed_permissions"])
    delegated_upstream = boundary_config["delegate_to_upstream"]
    enable_nanny_check = bool(check_nanny_layers or delegated_upstream)
    forbidden_paths = [
        PurePosixPath(p.strip().strip("/")).as_posix()
        for p in boundary_config["forbidden_paths"]
        if p.strip().strip("/")
    ]

    findings: list[dict[str, Any]] = []
    skipped_symlinks: list[str] = []
    files_scanned = 0
    flagged_forbidden_paths: set[str] = set()

    # Check 5 (direct check): Declared forbidden_paths even if nested under ignored dirs like vendor/
    for fp in forbidden_paths:
        if ".." in PurePosixPath(fp).parts:
            continue
        candidate = root / fp
        if candidate.exists() or candidate.is_symlink():
            if not candidate.is_symlink() and _is_within(candidate, root_resolved):
                flagged_forbidden_paths.add(fp)
                findings.append(
                    {
                        "severity": "violation",
                        "check": "declared_non_goal_violation",
                        "category": "forbidden_path",
                        "file": fp,
                        "matched_term": fp,
                        "message": f"Forbidden path '{fp}' exists in repository.",
                        "recommendation": f"Remove forbidden path '{fp}' per PRODUCT_BOUNDARY non-goals.",
                    }
                )

    for dirpath_str, dirnames, filenames in os.walk(root, topdown=True, followlinks=False):
        dirpath = Path(dirpath_str)
        kept_dirs: list[str] = []

        for dname in sorted(dirnames):
            if dname in ignore_dirs:
                continue
            full_dir = dirpath / dname
            rel_dir = full_dir.relative_to(root).as_posix()

            if full_dir.is_symlink():
                skipped_symlinks.append(rel_dir)
                if not _is_within(full_dir, root_resolved):
                    findings.append(
                        {
                            "severity": "violation",
                            "check": "path_safety",
                            "file": rel_dir,
                            "message": f"Escaping directory symlink '{rel_dir}' resolves outside repository root.",
                            "recommendation": "Remove symlinks pointing outside the repository root.",
                        }
                    )
                continue

            # Check 3: Model bundle directories (.mlpackage, .mlmodelc)
            if dname.lower().endswith(MODEL_BUNDLE_DIR_SUFFIXES):
                findings.append(
                    {
                        "severity": "violation",
                        "check": "embedded_heavy_ml_artifact",
                        "file": rel_dir,
                        "size_bytes": 0,
                        "artifact_type": Path(dname).suffix.lstrip(".").lower(),
                        "message": f"Embedded ML model package directory '{rel_dir}' detected in repository.",
                        "recommendation": (
                            "Remove bundled CoreML/ML packages from the repository or delegate inference externally."
                        ),
                    }
                )
                continue

            # Check 5: Declared forbidden_paths (directory match)
            for fp in forbidden_paths:
                if (rel_dir == fp or rel_dir.startswith(fp + "/")) and fp not in flagged_forbidden_paths:
                    flagged_forbidden_paths.add(fp)
                    findings.append(
                        {
                            "severity": "violation",
                            "check": "declared_non_goal_violation",
                            "category": "forbidden_path",
                            "file": rel_dir,
                            "matched_term": fp,
                            "message": f"Forbidden path '{fp}' exists in repository ('{rel_dir}').",
                            "recommendation": f"Remove forbidden path '{fp}' per PRODUCT_BOUNDARY non-goals.",
                        }
                    )

            kept_dirs.append(dname)

        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            full_file = dirpath / fname
            rel_file = full_file.relative_to(root).as_posix()

            if full_file.is_symlink():
                skipped_symlinks.append(rel_file)
                if not _is_within(full_file, root_resolved):
                    findings.append(
                        {
                            "severity": "violation",
                            "check": "path_safety",
                            "file": rel_file,
                            "message": f"Escaping file symlink '{rel_file}' resolves outside repository root.",
                            "recommendation": "Remove symlinks pointing outside the repository root.",
                        }
                    )
                continue

            files_scanned += 1

            # Check 5: Declared forbidden_paths (file match)
            for fp in forbidden_paths:
                if (rel_file == fp or rel_file.startswith(fp + "/")) and fp not in flagged_forbidden_paths:
                    flagged_forbidden_paths.add(fp)
                    findings.append(
                        {
                            "severity": "violation",
                            "check": "declared_non_goal_violation",
                            "category": "forbidden_path",
                            "file": rel_file,
                            "matched_term": fp,
                            "message": f"Forbidden path '{fp}' exists in repository ('{rel_file}').",
                            "recommendation": f"Remove forbidden path '{fp}' per PRODUCT_BOUNDARY non-goals.",
                        }
                    )

            # Skip self-matching the boundary doc itself
            if boundary_doc_resolved is not None and full_file.resolve() == boundary_doc_resolved:
                continue

            # Check 1: Cross-repo / sibling path coupling
            if fname in MANIFEST_FILENAMES:
                _check_sibling_coupling(full_file, rel_file, root_resolved, findings)

            # Check 2: OS permission & entitlement creep
            _check_os_permissions(full_file, rel_file, allowed_permissions, findings)

            # Check 3: Embedded heavy ML / model artifacts
            _check_embedded_ml_file(full_file, rel_file, min_bin_bytes, findings)

            # Check 4: Duplicate protocol / host nanny-layer heuristics
            if enable_nanny_check:
                _check_nanny_layer(full_file, rel_file, min_nanny_tokens, delegated_upstream, findings)

            # Check 5: Declared non-goals / forbidden capabilities
            if boundary_doc_path is not None:
                _check_declared_non_goals(full_file, rel_file, boundary_config, findings)

    checks_executed = [
        "cross_repo_sibling_coupling",
        "os_permission_creep",
        "embedded_heavy_ml_artifact",
    ]
    if enable_nanny_check:
        checks_executed.append("duplicate_protocol_nanny_layer")
    if boundary_doc_path is not None:
        checks_executed.append("declared_non_goal_violation")

    by_check = {
        "cross_repo_sibling_coupling": 0,
        "os_permission_creep": 0,
        "embedded_heavy_ml_artifact": 0,
        "duplicate_protocol_nanny_layer": 0,
        "declared_non_goal_violation": 0,
        "path_safety": 0,
    }
    for f in findings:
        ck = f.get("check", "")
        if ck in by_check:
            by_check[ck] += 1

    violations_count = sum(1 for f in findings if f.get("severity") in ("violation", "error"))
    warnings_count = sum(1 for f in findings if f.get("severity") == "warning")

    report = {
        "status": "fail" if violations_count > 0 else "pass",
        "skill": "product-boundary-audit",
        "version": VERSION,
        "boundary_doc": boundary_doc_rel,
        "nanny_check_enabled": enable_nanny_check,
        "checks_executed": checks_executed,
        "boundary_config": boundary_config,
        "summary": {
            "files_scanned": files_scanned,
            "violations_count": violations_count,
            "warnings_count": warnings_count,
            "skipped_symlinks_count": len(skipped_symlinks),
            "by_check": by_check,
        },
        "findings": findings,
    }
    return report, EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit_product_boundary.py",
        description=(
            "Deterministic product-boundary & anti-overdesign auditor with structured --json output."
        ),
    )
    parser.add_argument(
        "--root",
        default=".",
        help="Target repository root directory to audit (default: current directory).",
    )
    parser.add_argument(
        "--boundary-doc",
        default=None,
        help="Optional path to PRODUCT_BOUNDARY.md or .boundary.json.",
    )
    parser.add_argument(
        "--check-nanny-layers",
        action="store_true",
        help="Force Check 4 (duplicate protocol/host nanny-layer heuristic) even without delegate_to_upstream.",
    )
    parser.add_argument(
        "--min-nanny-tokens",
        type=int,
        default=8,
        help="Minimum distinct shell-denylist tokens in a file to trigger nanny-layer finding (default: 8).",
    )
    parser.add_argument(
        "--min-bin-bytes",
        type=int,
        default=1048576,
        help="Minimum .bin file size in bytes flagged as a heavy model blob (default: 1048576).",
    )
    parser.add_argument(
        "--ignore-dir",
        action="append",
        default=[],
        help="Repeatable directory name to ignore during traversal.",
    )
    parser.add_argument(
        "--fail-on-violation",
        action="store_true",
        help="Exit with code 2 when one or more boundary violations are detected.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit structured JSON report to stdout.",
    )
    return parser


def _print_human(report: dict[str, Any]) -> None:
    if report.get("status") == "error":
        print(f"status=error error={report.get('error', 'unknown')}", file=sys.stderr)
        return
    s = report["summary"]
    print(
        f"status={report['status']} files_scanned={s['files_scanned']} "
        f"violations={s['violations_count']} warnings={s['warnings_count']} "
        f"boundary_doc={report['boundary_doc'] or 'none'}"
    )
    for f in report["findings"]:
        loc = f":{f['line']}" if "line" in f else ""
        print(f"  [{f['severity'].upper()}] {f['check']} ({f['file']}{loc}): {f['message']}")


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    root = Path(args.root)
    boundary_doc = Path(args.boundary_doc) if args.boundary_doc else None
    report, code = run_audit(
        root=root,
        boundary_doc_arg=boundary_doc,
        check_nanny_layers=bool(args.check_nanny_layers),
        min_nanny_tokens=max(1, int(args.min_nanny_tokens)),
        min_bin_bytes=max(1, int(args.min_bin_bytes)),
        extra_ignore_dirs=set(args.ignore_dir),
    )

    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_human(report)

    if code != EXIT_OK:
        return code
    if args.fail_on_violation and report["summary"]["violations_count"] > 0:
        return EXIT_VIOLATION
    return EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
