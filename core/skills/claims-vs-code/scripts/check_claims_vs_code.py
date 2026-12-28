#!/usr/bin/env python3
"""Cross-check docs/README/UI claims against actual source code evidence (stdlib only)."""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

VERSION = "1.0.0"

IGNORE_DIRS = {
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
    "Pods",
}

DOC_EXTENSIONS = {
    ".md",
    ".txt",
    ".rst",
    ".strings",
    ".xcstrings",
    ".json",
    ".yml",
    ".yaml",
    ".html",
    ".htm",
}

SRC_EXTENSIONS = {
    ".swift",
    ".rs",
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
    ".m",
    ".mm",
    ".plist",
    ".toml",
    ".json",
    ".yaml",
    ".yml",
}

CLAIM_PATTERNS: list[tuple[str, re.Pattern[str]]] = [
    (
        "offline",
        re.compile(
            r"\b(?:100%\s+offline|offline[- ]first|works?\s+offline|fully\s+offline|"
            r"local[- ]only|fully\s+local|offline)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "zero_network",
        re.compile(
            r"\b(?:zero\s+network|no\s+network|never\s+connects?|never\s+phones?\s+home|"
            r"no\s+internet|without\s+internet)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "no_telemetry",
        re.compile(
            r"\b(?:no\s+telemetry|zero\s+telemetry|no\s+analytics|zero\s+analytics|"
            r"no\s+tracking|zero\s+tracking|collects?\s+no\s+data|no\s+data\s+collected)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "free_forever",
        re.compile(
            r"\b(?:free\s+forever|always\s+free|100%\s+free|completely\s+free|"
            r"no\s+subscription|no\s+paywall|no\s+in[- ]app\s+purchase)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "open_source",
        re.compile(
            r"\b(?:open[- ]source|mit\s+license|apache[- ]2\.0|gplv?[23]|bsd[- ][23][- ]clause)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "pro_tier",
        re.compile(
            r"\b(?:pro\s+tier|pro\s+plan|unlock\s+pro|upgrade\s+to\s+pro|go\s+pro|"
            r"pro\s+subscription|pro\s+version)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "numeric_size_mb",
        re.compile(r"\b\d+(?:\.\d+)?\s*MB\b"),
    ),
    (
        "numeric_latency_ms",
        re.compile(r"\b\d+(?:\.\d+)?\s*ms\b"),
    ),
]

EVIDENCE_PATTERNS: dict[str, re.Pattern[str]] = {
    "network": re.compile(
        r"(?:\bURLSession\b|\bfetch\s*\(|\breqwest\b|\baxios\b|\bCFNetwork\b|"
        r"\bNWConnection\b|\burllib\b|\brequests\.(?:get|post|put|delete|head|patch|request)\b|"
        r"\bhttpx\b|\baiohttp\b|\bnet/http\b|\bokhttp\b|\bretrofit\b|https?://[^\s'\"<>]+)",
        re.IGNORECASE,
    ),
    "analytics": re.compile(
        r"\b(?:FirebaseAnalytics|Mixpanel|Amplitude|PostHog|Sentry|Segment|"
        r"TelemetryClient|GoogleAnalytics|Crashlytics|AppCenter|ATTrackingManager|"
        r"plausible|umami|gtag\s*\()\b",
        re.IGNORECASE,
    ),
    "billing": re.compile(
        r"\b(?:StoreKit|SKPayment|SKProduct|Transaction\.currentEntitlements|"
        r"Product\.products|RevenueCat|Purchases\.|billingClient|lemonsqueezy|"
        r"lemon_squeezy|stripe|paddle)\b",
        re.IGNORECASE,
    ),
    "plist_keys": re.compile(
        r"\b(?:NSAppTransportSecurity|NSAllowsArbitraryLoads|"
        r"NSUserTrackingUsageDescription|NSLocationWhenInUseUsageDescription|"
        r"NSMicrophoneUsageDescription|NSCameraUsageDescription|"
        r"com\.apple\.developer\.in-app-payments)\b"
    ),
}

BENIGN_URL_RE = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1|0\.0\.0\.0|\[::1\]|example\.com|"
    r"www\.w3\.org|www\.apple\.com/DTDs|schemas\.|json-schema\.org|"
    r"xmlns\.|purl\.org|opensource\.org|spdx\.org)",
    re.IGNORECASE,
)

URL_EXTRACT_RE = re.compile(r"https?://[^\s'\"<>)]+", re.IGNORECASE)


def _iter_files(paths: list[Path], extensions: set[str]) -> list[tuple[Path, str]]:
    collected: list[tuple[Path, str]] = []
    seen: set[Path] = set()
    for raw_path in paths:
        resolved = raw_path.resolve()
        if resolved.is_file():
            if resolved not in seen:
                seen.add(resolved)
                collected.append((resolved, resolved.name))
            continue
        if not resolved.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(resolved):
            dirnames[:] = sorted(d for d in dirnames if d not in IGNORE_DIRS)
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                if fpath.suffix.lower() not in extensions and fpath.name not in {"Info.plist", "README", "LICENSE"}:
                    continue
                if fpath in seen:
                    continue
                seen.add(fpath)
                rel = fpath.relative_to(resolved).as_posix()
                collected.append((fpath, rel))
    collected.sort(key=lambda item: (item[1], str(item[0])))
    return collected


def _snippet(line: str, max_len: int = 140) -> str:
    text = line.strip()
    if len(text) <= max_len:
        return text
    return text[: max_len - 3] + "..."


def _has_license_file(roots: list[Path]) -> bool:
    candidates: set[Path] = set()
    for p in roots:
        r = p.resolve()
        if r.is_file():
            candidates.add(r.parent)
            candidates.add(r.parent.parent)
        elif r.is_dir():
            candidates.add(r)
            candidates.add(r.parent)
    for directory in candidates:
        if not directory.is_dir():
            continue
        for name in ("LICENSE", "LICENSE.md", "LICENSE.txt", "COPYING", "COPYING.md"):
            if (directory / name).is_file():
                return True
    return False


def _line_has_real_network_evidence(line: str) -> bool:
    # Check non-URL network tokens first.
    urls = URL_EXTRACT_RE.findall(line)
    if urls:
        non_benign_url = any(not BENIGN_URL_RE.match(u) for u in urls)
        line_without_urls = URL_EXTRACT_RE.sub("", line)
        if EVIDENCE_PATTERNS["network"].search(line_without_urls):
            return True
        return non_benign_url
    return bool(EVIDENCE_PATTERNS["network"].search(line))


def scan_claims(doc_paths: list[Path]) -> list[dict[str, Any]]:
    claims: list[dict[str, Any]] = []
    for fpath, rel in _iter_files(doc_paths, DOC_EXTENSIONS):
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            for claim_type, pattern in CLAIM_PATTERNS:
                m = pattern.search(line)
                if not m:
                    continue
                claims.append(
                    {
                        "type": claim_type,
                        "file": rel,
                        "line": lineno,
                        "match": m.group(0),
                        "text": _snippet(line),
                    }
                )
    claims.sort(key=lambda c: (c["type"], c["file"], c["line"], c["match"]))
    return claims


def scan_evidence(src_paths: list[Path]) -> dict[str, list[dict[str, Any]]]:
    evidence: dict[str, list[dict[str, Any]]] = {
        "network": [],
        "analytics": [],
        "billing": [],
        "plist_keys": [],
    }
    for fpath, rel in _iter_files(src_paths, SRC_EXTENSIONS):
        try:
            text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for lineno, line in enumerate(text.splitlines(), start=1):
            stripped = line.strip()
            if not stripped:
                continue
            if _line_has_real_network_evidence(line):
                evidence["network"].append(
                    {
                        "kind": "network",
                        "file": rel,
                        "line": lineno,
                        "location": f"{rel}:{lineno}",
                        "text": _snippet(line),
                    }
                )
            for kind in ("analytics", "billing", "plist_keys"):
                m = EVIDENCE_PATTERNS[kind].search(line)
                if m:
                    evidence[kind].append(
                        {
                            "kind": kind,
                            "file": rel,
                            "line": lineno,
                            "location": f"{rel}:{lineno}",
                            "match": m.group(0),
                            "text": _snippet(line),
                        }
                    )
    for kind in evidence:
        evidence[kind].sort(key=lambda e: (e["file"], e["line"], e["text"]))
    return evidence


def cross_check(
    claims: list[dict[str, Any]],
    evidence: dict[str, list[dict[str, Any]]],
    license_present: bool,
) -> list[dict[str, Any]]:
    discrepancies: list[dict[str, Any]] = []
    tracking_plist = [
        e for e in evidence["plist_keys"] if e.get("match") == "NSUserTrackingUsageDescription"
    ]
    iap_plist = [
        e
        for e in evidence["plist_keys"]
        if e.get("match") == "com.apple.developer.in-app-payments"
    ]

    for claim in claims:
        ctype = claim["type"]
        loc = f"{claim['file']}:{claim['line']}"
        if ctype in ("offline", "zero_network") and evidence["network"]:
            discrepancies.append(
                {
                    "rule_id": f"{ctype}_vs_network",
                    "severity": "high",
                    "claim_location": loc,
                    "claim": claim,
                    "evidence": evidence["network"][:10],
                    "message": (
                        f"Claim '{claim['match']}' conflicts with "
                        f"{len(evidence['network'])} network reference(s) in source."
                    ),
                }
            )
        elif ctype == "no_telemetry" and (evidence["analytics"] or tracking_plist):
            combined = evidence["analytics"] + tracking_plist
            discrepancies.append(
                {
                    "rule_id": "no_telemetry_vs_analytics",
                    "severity": "high",
                    "claim_location": loc,
                    "claim": claim,
                    "evidence": combined[:10],
                    "message": (
                        f"Claim '{claim['match']}' conflicts with "
                        f"{len(combined)} analytics/tracking reference(s) in source."
                    ),
                }
            )
        elif ctype == "free_forever" and (evidence["billing"] or iap_plist):
            combined = evidence["billing"] + iap_plist
            discrepancies.append(
                {
                    "rule_id": "free_forever_vs_billing",
                    "severity": "high",
                    "claim_location": loc,
                    "claim": claim,
                    "evidence": combined[:10],
                    "message": (
                        f"Claim '{claim['match']}' conflicts with "
                        f"{len(combined)} billing/IAP reference(s) in source."
                    ),
                }
            )
        elif ctype == "pro_tier" and not (evidence["billing"] or iap_plist):
            discrepancies.append(
                {
                    "rule_id": "pro_tier_missing_billing",
                    "severity": "medium",
                    "claim_location": loc,
                    "claim": claim,
                    "evidence": [],
                    "message": (
                        f"Claim '{claim['match']}' has no matching billing/StoreKit "
                        "implementation in source."
                    ),
                }
            )
        elif ctype == "open_source" and not license_present:
            discrepancies.append(
                {
                    "rule_id": "open_source_missing_license",
                    "severity": "medium",
                    "claim_location": loc,
                    "claim": claim,
                    "evidence": [],
                    "message": (
                        f"Claim '{claim['match']}' found but no LICENSE/COPYING file "
                        "was detected."
                    ),
                }
            )
        elif ctype in ("numeric_size_mb", "numeric_latency_ms"):
            discrepancies.append(
                {
                    "rule_id": f"verify_{ctype}",
                    "severity": "info",
                    "claim_location": loc,
                    "claim": claim,
                    "evidence": [],
                    "message": (
                        f"Numeric claim '{claim['match']}' requires artifact/runtime "
                        "measurement to verify."
                    ),
                }
            )

    sev_rank = {"high": 0, "medium": 1, "info": 2}
    discrepancies.sort(
        key=lambda d: (sev_rank[d["severity"]], d["rule_id"], d["claim_location"])
    )
    return discrepancies


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description=(
            "Cross-check README/doc/UI claims against source code network, "
            "analytics, billing, and Info.plist evidence with file:line citations."
        )
    )
    parser.add_argument(
        "--docs",
        action="append",
        required=True,
        help="Documentation/README/UI strings directory or file (repeatable).",
    )
    parser.add_argument(
        "--src",
        action="append",
        required=True,
        help="Source code directory or file to inspect (repeatable).",
    )
    parser.add_argument(
        "--fail-on-discrepancy",
        action="store_true",
        help="Exit non-zero (2) if any high or medium discrepancy is detected.",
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
    doc_paths = [Path(p) for p in args.docs]
    src_paths = [Path(p) for p in args.src]

    missing = [str(p) for p in (doc_paths + src_paths) if not p.exists()]
    if missing:
        msg = f"path(s) not found: {', '.join(missing)}"
        if args.json:
            print(json.dumps({"tool": "claims-vs-code", "ok": False, "error": msg}))
        else:
            print(f"error: {msg}", file=sys.stderr)
        return 1

    claims = scan_claims(doc_paths)
    evidence = scan_evidence(src_paths)
    license_present = _has_license_file(doc_paths + src_paths)
    discrepancies = cross_check(claims, evidence, license_present)

    high_count = sum(1 for d in discrepancies if d["severity"] == "high")
    med_count = sum(1 for d in discrepancies if d["severity"] == "medium")
    info_count = sum(1 for d in discrepancies if d["severity"] == "info")

    report = {
        "tool": "claims-vs-code",
        "version": VERSION,
        "docs": [str(p) for p in doc_paths],
        "src": [str(p) for p in src_paths],
        "license_present": license_present,
        "summary": {
            "claims_found": len(claims),
            "network_evidence": len(evidence["network"]),
            "analytics_evidence": len(evidence["analytics"]),
            "billing_evidence": len(evidence["billing"]),
            "plist_key_evidence": len(evidence["plist_keys"]),
            "high_discrepancies": high_count,
            "medium_discrepancies": med_count,
            "info_checks": info_count,
        },
        "claims": claims,
        "evidence": evidence,
        "discrepancies": discrepancies,
        "ok": (high_count + med_count) == 0,
    }

    if args.json:
        print(json.dumps(report, indent=2, sort_keys=False))
    else:
        s = report["summary"]
        print(
            f"claims-vs-code: claims={s['claims_found']} "
            f"high={s['high_discrepancies']} medium={s['medium_discrepancies']} "
            f"info={s['info_checks']} license={license_present}"
        )
        for d in discrepancies:
            print(f"  [{d['severity']}] {d['rule_id']} @ {d['claim_location']} - {d['message']}")

    if args.fail_on_discrepancy and (high_count + med_count) > 0:
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
