#!/usr/bin/env python3
"""Audit iOS projects for App Store submission gates and compiled binary path leaks."""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1

_SKIP_DIRS = frozenset(
    {".git", ".build", "DerivedData", "Pods", "Carthage", "node_modules", "__pycache__", ".swiftpm"}
)
_TEST_DIR_MARKERS = frozenset({"Tests", "UITests", "UnitTests", "SnapshotTests"})

_HOME_PATH_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+|"
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+"
    r")"
)
_SCHEME_VALID_RE = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*$")

# Swift API usage -> required Info.plist UsageDescription key(s).
_API_USAGE_RULES: tuple[tuple[str, re.Pattern[str], tuple[str, ...]], ...] = (
    ("camera", re.compile(r"\bAVCaptureDevice\b"), ("NSCameraUsageDescription",)),
    ("microphone", re.compile(r"\b(?:AVAudioRecorder|AVAudioEngine|AVAudioSession\.RecordPermission)\b"), ("NSMicrophoneUsageDescription",)),
    ("speech", re.compile(r"\bSFSpeechRecognizer\b"), ("NSSpeechRecognitionUsageDescription",)),
    ("photos", re.compile(r"\bPHPhotoLibrary\b"), ("NSPhotoLibraryUsageDescription",)),
    ("location", re.compile(r"\bCLLocationManager\b"), ("NSLocationWhenInUseUsageDescription", "NSLocationAlwaysAndWhenInUseUsageDescription")),
    ("contacts", re.compile(r"\bCNContactStore\b"), ("NSContactsUsageDescription",)),
    ("calendars", re.compile(r"\bEKEventStore\b"), ("NSCalendarsUsageDescription", "NSCalendarsFullAccessUsageDescription")),
    ("bluetooth", re.compile(r"\bCBCentralManager\b"), ("NSBluetoothAlwaysUsageDescription",)),
    ("face_id", re.compile(r"\bLAContext\b"), ("NSFaceIDUsageDescription",)),
)

# Guideline 3.1.1 external payment / steering patterns for iOS/shared Swift code.
_PAYMENT_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("stripe", re.compile(r"\bstripe\b", re.IGNORECASE)),
    ("paypal", re.compile(r"\bpaypal\b", re.IGNORECASE)),
    ("lemonsqueezy", re.compile(r"\blemon[\s_-]?squeezy\b", re.IGNORECASE)),
    ("creem", re.compile(r"\bcreem\b", re.IGNORECASE)),
    ("paddle", re.compile(r"\bpaddle\s*(?:sdk|checkout|pay|billing)\b", re.IGNORECASE)),
    ("gumroad", re.compile(r"\bgumroad\b", re.IGNORECASE)),
    (
        "external_checkout_url",
        re.compile(r"https?://[^\s\"'<>)]*/(?:checkout|billing|subscribe|pricing|buy|pay)(?:[/?#\"'\s]|$)", re.IGNORECASE),
    ),
    ("license_key_ui", re.compile(r"\b(?:licenseKey|license_key|activateLicense)\b")),
)

_LOCAL_STORE_RE = re.compile(
    r"(?:"
    r"\.documentDirectory|"
    r"\.applicationSupportDirectory|"
    r"\bModelContainer\b|"
    r"\bNSPersistentContainer\b|"
    r"\bsqlite3?_open\b|"
    r"\.sqlite\b"
    r")"
)

_IF_RE = re.compile(r"^\s*#if\s+(.+)$")
_ELSEIF_RE = re.compile(r"^\s*#elseif\s+(.+)$")
_ELSE_RE = re.compile(r"^\s*#else\b")
_ENDIF_RE = re.compile(r"^\s*#endif\b")


def _redact_home_path(raw: str) -> str:
    if raw.startswith("/Users/"):
        return "/Users/[REDACTED_USER]"
    if raw.startswith("/home/"):
        return "/home/[REDACTED_USER]"
    drive = raw[:2]
    sep = "\\" if "\\" in raw else "/"
    return f"{drive}{sep}Users{sep}[REDACTED_USER]"


def _is_test_path(rel_path: Path) -> bool:
    return any(part in _TEST_DIR_MARKERS or part.endswith("Tests") for part in rel_path.parts)


def _walk_project_files(project_dir: Path) -> list[Path]:
    collected: list[Path] = []
    for root, dirs, filenames in os.walk(project_dir):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        root_path = Path(root)
        for fname in sorted(filenames):
            collected.append(root_path / fname)
    return collected


def _classify_if_condition(cond: str) -> str:
    """Classify Swift #if condition as 'macos_only', 'ios_or_shared', or 'other'."""
    compact = cond.strip()
    if "os(iOS)" in compact or "targetEnvironment(macCatalyst)" in compact:
        return "ios_or_shared"
    if "os(macOS)" in compact and "os(iOS)" not in compact:
        return "macos_only"
    return "other"


def _iter_ios_relevant_swift_lines(text: str) -> list[tuple[int, str]]:
    """Return (line_no, code_line) excluding lines strictly guarded by #if os(macOS)."""
    stack: list[tuple[str, bool]] = []  # (branch_kind, macos_only_seen_on_if)
    result: list[tuple[int, str]] = []

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        m_if = _IF_RE.match(raw_line)
        if m_if:
            kind = _classify_if_condition(m_if.group(1))
            stack.append((kind, kind == "macos_only"))
            continue
        m_elseif = _ELSEIF_RE.match(raw_line)
        if m_elseif:
            if stack:
                kind = _classify_if_condition(m_elseif.group(1))
                _, prev_mac = stack.pop()
                stack.append((kind, prev_mac or kind == "macos_only"))
            continue
        if _ELSE_RE.match(raw_line):
            if stack:
                prev_kind, prev_mac = stack.pop()
                new_kind = "ios_or_shared" if prev_kind == "macos_only" else ("macos_only" if prev_kind == "ios_or_shared" else "other")
                stack.append((new_kind, prev_mac))
            continue
        if _ENDIF_RE.match(raw_line):
            if stack:
                stack.pop()
            continue

        if any(kind == "macos_only" for kind, _ in stack):
            continue

        stripped = raw_line.strip()
        if stripped.startswith("//"):
            continue
        # Strip inline line comment naively when outside quotes.
        if "//" in raw_line and "http://" not in raw_line and "https://" not in raw_line:
            raw_line = raw_line.split("//", 1)[0]
        result.append((line_no, raw_line))
    return result


def _add_finding(
    findings: list[dict[str, Any]],
    severity: str,
    rule: str,
    file_rel: str,
    message: str,
    line: int | None = None,
) -> None:
    entry: dict[str, Any] = {
        "severity": severity,
        "rule": rule,
        "file": file_rel,
        "message": message,
    }
    if line is not None:
        entry["line"] = line
    findings.append(entry)


def _extract_strings_from_binary(binary_path: Path) -> list[str]:
    strings_bin = shutil.which("strings")
    if strings_bin is not None:
        try:
            proc = subprocess.run(
                [strings_bin, str(binary_path)],
                shell=False,
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            if proc.returncode == 0:
                return proc.stdout.splitlines()
        except (OSError, subprocess.TimeoutExpired):
            pass

    # Pure-Python fallback: extract printable ASCII runs of length >= 6.
    data = binary_path.read_bytes()
    return [m.group(0).decode("ascii", errors="ignore") for m in re.finditer(rb"[\x20-\x7e]{6,}", data)]


def audit_ios_project(project_dir: Path, binary_path: Path | None = None) -> dict[str, Any]:
    """Run all App Store gate checks on project_dir (and optional binary)."""
    findings: list[dict[str, Any]] = []
    all_files = _walk_project_files(project_dir)

    info_plists: list[str] = []
    privacy_manifests: list[str] = []
    url_schemes: list[str] = []
    present_usage_keys: set[str] = set()
    has_encryption_flag = False
    swift_files: list[tuple[Path, Path]] = []

    for fpath in all_files:
        rel = fpath.relative_to(project_dir)
        if _is_test_path(rel):
            continue
        if fpath.name == "Info.plist":
            info_plists.append(str(rel))
            try:
                with fpath.open("rb") as handle:
                    plist_data = plistlib.load(handle)
            except (OSError, plistlib.InvalidFileException) as exc:
                _add_finding(findings, "error", "info_plist_invalid", str(rel), f"failed to parse plist: {exc}")
                continue

            if not isinstance(plist_data, dict):
                _add_finding(findings, "error", "info_plist_invalid", str(rel), "Info.plist root must be a dictionary")
                continue

            if "ITSAppUsesNonExemptEncryption" in plist_data:
                if isinstance(plist_data["ITSAppUsesNonExemptEncryption"], bool):
                    has_encryption_flag = True
                else:
                    _add_finding(
                        findings,
                        "error",
                        "invalid_encryption_key",
                        str(rel),
                        "ITSAppUsesNonExemptEncryption must be a boolean",
                    )

            for key, val in plist_data.items():
                if isinstance(key, str) and key.endswith("UsageDescription"):
                    if isinstance(val, str) and val.strip():
                        present_usage_keys.add(key)
                    else:
                        _add_finding(
                            findings,
                            "error",
                            "empty_usage_description",
                            str(rel),
                            f"usage description key '{key}' is empty or non-string",
                        )

            url_types = plist_data.get("CFBundleURLTypes")
            if isinstance(url_types, list):
                for entry in url_types:
                    if not isinstance(entry, dict):
                        continue
                    schemes = entry.get("CFBundleURLSchemes")
                    if isinstance(schemes, list):
                        for scheme in schemes:
                            if not isinstance(scheme, str) or not scheme.strip():
                                _add_finding(
                                    findings,
                                    "error",
                                    "invalid_url_scheme",
                                    str(rel),
                                    "CFBundleURLSchemes contains an empty or non-string entry",
                                )
                            elif not _SCHEME_VALID_RE.match(scheme):
                                _add_finding(
                                    findings,
                                    "warning",
                                    "unusual_url_scheme",
                                    str(rel),
                                    f"URL scheme '{scheme}' contains unusual characters",
                                )
                            else:
                                url_schemes.append(scheme)

        elif fpath.name == "PrivacyInfo.xcprivacy":
            privacy_manifests.append(str(rel))
            try:
                with fpath.open("rb") as handle:
                    manifest = plistlib.load(handle)
                if not isinstance(manifest, dict):
                    _add_finding(
                        findings,
                        "error",
                        "privacy_manifest_invalid",
                        str(rel),
                        "PrivacyInfo.xcprivacy root must be a dictionary",
                    )
            except (OSError, plistlib.InvalidFileException) as exc:
                _add_finding(
                    findings,
                    "error",
                    "privacy_manifest_invalid",
                    str(rel),
                    f"failed to parse PrivacyInfo.xcprivacy: {exc}",
                )

        elif fpath.suffix == ".swift":
            swift_files.append((fpath, rel))

    if not info_plists:
        _add_finding(findings, "error", "info_plist_missing", ".", "no Info.plist found in project directory")
    elif not has_encryption_flag:
        _add_finding(
            findings,
            "error",
            "missing_encryption_declaration",
            info_plists[0],
            "missing ITSAppUsesNonExemptEncryption boolean in Info.plist",
        )

    if not privacy_manifests:
        _add_finding(
            findings,
            "error",
            "privacy_manifest_missing",
            ".",
            "missing PrivacyInfo.xcprivacy manifest in project directory",
        )

    # Swift scans: Guideline 3.1.1 payment steering, API usage descriptions, backup exclusion.
    detected_api_reqs: dict[str, tuple[str, tuple[str, ...]]] = {}
    has_local_store = False
    local_store_sample_file: str | None = None
    has_backup_exclusion = False

    for fpath, rel in swift_files:
        text = fpath.read_text(encoding="utf-8", errors="replace")
        if "isExcludedFromBackup" in text:
            has_backup_exclusion = True

        ios_lines = _iter_ios_relevant_swift_lines(text)
        for line_no, code_line in ios_lines:
            # 1. Payment steering check (Guideline 3.1.1)
            for rule_id, pattern in _PAYMENT_RULES:
                if pattern.search(code_line):
                    _add_finding(
                        findings,
                        "error",
                        "guideline_3_1_1_external_payment",
                        str(rel),
                        f"potential external payment/steering reference ({rule_id}) in iOS/shared Swift code",
                        line_no,
                    )

            # 2. API usage implying Info.plist UsageDescription
            for api_label, api_re, req_keys in _API_USAGE_RULES:
                if api_label not in detected_api_reqs and api_re.search(code_line):
                    detected_api_reqs[api_label] = (str(rel), req_keys)

            # 3. Local persistent store indicator
            if not has_local_store and _LOCAL_STORE_RE.search(code_line):
                has_local_store = True
                local_store_sample_file = str(rel)

    for api_label, (sample_rel, req_keys) in sorted(detected_api_reqs.items()):
        if not any(key in present_usage_keys for key in req_keys):
            _add_finding(
                findings,
                "error",
                "missing_usage_description",
                sample_rel,
                f"API usage '{api_label}' requires one of: {', '.join(req_keys)}",
            )

    if has_local_store and not has_backup_exclusion:
        _add_finding(
            findings,
            "warning",
            "missing_backup_exclusion",
            local_store_sample_file or ".",
            "local data store APIs detected without any 'isExcludedFromBackup' setting in Swift source",
        )

    # Optional compiled binary strings leak check.
    binary_checked = False
    if binary_path is not None:
        if not binary_path.is_file():
            _add_finding(
                findings,
                "error",
                "binary_not_found",
                str(binary_path),
                "specified --binary file does not exist",
            )
        else:
            binary_checked = True
            seen_redacted: set[str] = set()
            leak_count = 0
            for text_line in _extract_strings_from_binary(binary_path):
                for match in _HOME_PATH_RE.finditer(text_line):
                    leak_count += 1
                    redacted = _redact_home_path(match.group(0))
                    if len(seen_redacted) < 5:
                        seen_redacted.add(redacted)
            if leak_count > 0:
                samples = ", ".join(sorted(seen_redacted))
                _add_finding(
                    findings,
                    "error",
                    "binary_path_leak",
                    binary_path.name,
                    f"found {leak_count} hardcoded user home path string(s) in binary (samples: {samples})",
                )

    errors_count = sum(1 for item in findings if item["severity"] == "error")
    warnings_count = sum(1 for item in findings if item["severity"] == "warning")

    return {
        "status": "fail" if errors_count > 0 else "pass",
        "project_dir": str(project_dir),
        "info_plists": info_plists,
        "privacy_manifests": privacy_manifests,
        "url_schemes": sorted(set(url_schemes)),
        "binary_checked": binary_checked,
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "findings": findings,
    }


def _print_human(report: dict[str, Any]) -> None:
    print(
        f"status={report['status']} info_plists={len(report['info_plists'])} "
        f"privacy_manifests={len(report['privacy_manifests'])} "
        f"url_schemes={len(report['url_schemes'])} "
        f"errors={report['errors_count']} warnings={report['warnings_count']}"
    )
    for finding in report["findings"]:
        loc = f":{finding['line']}" if "line" in finding else ""
        print(f"  [{finding['severity'].upper()}] {finding['file']}{loc} ({finding['rule']}): {finding['message']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit_ios_store_gate.py",
        description="Audit iOS projects for App Store readiness and binary path leaks.",
    )
    parser.add_argument("--project-dir", required=True, help="Root directory of the iOS project.")
    parser.add_argument("--binary", help="Optional compiled binary path for strings path-leak check.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    project_dir = Path(args.project_dir)
    if not project_dir.is_dir():
        err = {"status": "error", "error": f"project directory not found: {args.project_dir}"}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(err["error"], file=sys.stderr)
        return EXIT_ERROR

    binary_path = Path(args.binary) if args.binary else None
    report = audit_ios_project(project_dir=project_dir, binary_path=binary_path)
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_human(report)
    return EXIT_ERROR if report["errors_count"] > 0 else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
