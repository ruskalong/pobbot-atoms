#!/usr/bin/env python3
"""Audit i18n parity across Apple .xcstrings, JSON locale files, and Android strings.xml."""

from __future__ import annotations

import argparse
import json
import re
import sys
import xml.etree.ElementTree as ET
from collections import Counter
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1

# Match printf-style placeholders (%@, %d, %s, %1$@ , %.2f, %lld, etc.) excluding literal %%.
_PRINTF_RE = re.compile(
    r"%(?:(?P<pct>%)|(?:(?P<pos>\d+)\$)?[-+ #0]*(?:\d+)?(?:\.\d+)?(?:hh|h|ll|l|z|j|t|L)?(?P<type>[@diuoxXfFeEgGaAcsp]))"
)
# Match {name}, {0}, {{name}} style placeholders.
_BRACE_DOUBLE_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")
_BRACE_SINGLE_RE = re.compile(r"(?<!\{)\{\s*([A-Za-z0-9_.-]+)(?:[:!,][^{}]*)?\s*\}(?!\})")


def extract_format_specifiers(text: str) -> Counter[str]:
    """Extract normalized format specifier multiset from a localized string."""
    counts: Counter[str] = Counter()
    # Extract double braces first and blank them so single-brace regex won't double-count.
    def _double_sub(match: re.Match[str]) -> str:
        counts[f"{{{{{match.group(1)}}}}}"] += 1
        return " "

    cleaned = _BRACE_DOUBLE_RE.sub(_double_sub, text)
    for match in _BRACE_SINGLE_RE.finditer(cleaned):
        counts[f"{{{match.group(1)}}}"] += 1

    for match in _PRINTF_RE.finditer(cleaned):
        if match.group("pct"):
            continue
        spec_type = match.group("type")
        # Normalize %i -> %d so equivalent integer tokens match cleanly.
        if spec_type == "i":
            spec_type = "d"
        pos = match.group("pos")
        token = f"%{pos}${spec_type}" if pos else f"%{spec_type}"
        counts[token] += 1
    return counts


def _normalize_positional_equivalence(base_spec: Counter[str], target_spec: Counter[str]) -> bool:
    """Return True if specifiers match directly or via unpositioned-to-positioned parity."""
    if base_spec == target_spec:
        return True
    # Allow e.g. "%@ %d" <-> "%2$d %1$@" when types & counts match identically.
    def _strip_pos(counter: Counter[str]) -> Counter[str]:
        out: Counter[str] = Counter()
        for key, val in counter.items():
            stripped = re.sub(r"^%\d+\$", "%", key)
            out[stripped] += val
        return out

    return _strip_pos(base_spec) == _strip_pos(target_spec)


def _flatten_json(obj: Any, prefix: str = "") -> dict[str, str]:
    flat: dict[str, str] = {}
    if isinstance(obj, dict):
        for key, value in obj.items():
            full_key = f"{prefix}.{key}" if prefix else str(key)
            if isinstance(value, dict):
                flat.update(_flatten_json(value, full_key))
            elif isinstance(value, str):
                flat[full_key] = value
            elif value is None:
                flat[full_key] = ""
    return flat


def _extract_xcstrings_variations(node: dict[str, Any], key_prefix: str) -> dict[str, str]:
    results: dict[str, str] = {}
    string_unit = node.get("stringUnit")
    if isinstance(string_unit, dict):
        val = string_unit.get("value")
        results[key_prefix] = val if isinstance(val, str) else ""
    variations = node.get("variations")
    if isinstance(variations, dict):
        for var_kind, var_map in variations.items():
            if not isinstance(var_map, dict):
                continue
            for case_name, case_node in var_map.items():
                if isinstance(case_node, dict):
                    sub_key = f"{key_prefix}[{var_kind}.{case_name}]"
                    results.update(_extract_xcstrings_variations(case_node, sub_key))
    return results


def load_xcstrings(path: Path) -> tuple[str, dict[str, dict[str, str]]]:
    """Load Apple String Catalog (.xcstrings) into locale -> {key: value}."""
    data = json.loads(path.read_text(encoding="utf-8"))
    base_locale = str(data.get("sourceLanguage") or "en")
    strings_obj = data.get("strings") or {}
    locales: dict[str, dict[str, str]] = {base_locale: {}}

    for key, entry in strings_obj.items():
        if not isinstance(entry, dict):
            continue
        if entry.get("shouldTranslate") is False:
            continue
        locs = entry.get("localizations")
        if not isinstance(locs, dict):
            # Apple uses the key itself as base value when no explicit localization exists.
            locales[base_locale][key] = key
            continue
        if base_locale not in locs:
            locales[base_locale][key] = key
        for lang, loc_node in locs.items():
            if not isinstance(loc_node, dict):
                continue
            locales.setdefault(lang, {})
            extracted = _extract_xcstrings_variations(loc_node, key)
            if extracted:
                locales[lang].update(extracted)
            else:
                locales[lang][key] = ""

    return base_locale, locales


def load_json_locales(root: Path) -> tuple[str, dict[str, dict[str, str]]]:
    """Load flat or nested JSON locale files from a directory."""
    locales: dict[str, dict[str, str]] = {}
    direct_files = sorted(p for p in root.iterdir() if p.is_file() and p.suffix == ".json")
    if direct_files:
        for path in direct_files:
            locale = path.stem
            data = json.loads(path.read_text(encoding="utf-8"))
            locales[locale] = _flatten_json(data)
    else:
        # Support nested layout like locales/en/messages.json
        for sub in sorted(p for p in root.iterdir() if p.is_dir() and not p.name.startswith(".")):
            merged: dict[str, str] = {}
            for jf in sorted(sub.glob("*.json")):
                data = json.loads(jf.read_text(encoding="utf-8"))
                prefix = "" if len(list(sub.glob("*.json"))) == 1 else jf.stem
                merged.update(_flatten_json(data, prefix=prefix))
            if merged:
                locales[sub.name] = merged

    if "en" in locales:
        base_locale = "en"
    elif locales:
        base_locale = sorted(locales.keys())[0]
    else:
        base_locale = "en"
    return base_locale, locales


def load_android_xml_locales(root: Path) -> tuple[str, dict[str, dict[str, str]]]:
    """Load Android values*/strings.xml files from a res directory or parent folder."""
    locales: dict[str, dict[str, str]] = {}
    xml_files = sorted(root.rglob("strings.xml"))
    for path in xml_files:
        parent_name = path.parent.name
        if parent_name == "values":
            locale = "default"
        elif parent_name.startswith("values-"):
            locale = parent_name[len("values-"):]
        else:
            locale = parent_name
        tree = ET.parse(path)
        res_el = tree.getroot()
        entries: dict[str, str] = {}
        for child in res_el.findall("string"):
            if child.get("translatable", "true").lower() == "false":
                continue
            name = child.get("name")
            if not name:
                continue
            entries[name] = "".join(child.itertext())
        locales[locale] = entries

    if "default" in locales:
        base_locale = "default"
    elif "en" in locales:
        base_locale = "en"
    elif locales:
        base_locale = sorted(locales.keys())[0]
    else:
        base_locale = "default"
    return base_locale, locales


def detect_and_load(target: Path) -> tuple[str, str, dict[str, dict[str, str]]]:
    """Auto-detect localization format and load all locales."""
    if target.is_file():
        if target.suffix == ".xcstrings":
            base, locs = load_xcstrings(target)
            return "xcstrings", base, locs
        if target.suffix == ".json":
            # Peek if it's actually an xcstrings-shaped JSON catalog.
            data = json.loads(target.read_text(encoding="utf-8"))
            if isinstance(data, dict) and "sourceLanguage" in data and "strings" in data:
                base, locs = load_xcstrings(target)
                return "xcstrings", base, locs
            return "json", target.stem, {target.stem: _flatten_json(data)}
        if target.suffix == ".xml":
            base, locs = load_android_xml_locales(target.parent)
            return "android-xml", base, locs
        raise ValueError(f"unsupported file type: {target.suffix}")

    if not target.is_dir():
        raise FileNotFoundError(f"input path not found: {target}")

    if list(target.rglob("strings.xml")):
        base, locs = load_android_xml_locales(target)
        return "android-xml", base, locs

    xcstrings_files = sorted(target.glob("*.xcstrings"))
    if xcstrings_files:
        base, locs = load_xcstrings(xcstrings_files[0])
        return "xcstrings", base, locs

    base, locs = load_json_locales(target)
    return "json", base, locs


def audit_parity(
    fmt: str,
    base_locale: str,
    locales: dict[str, dict[str, str]],
    max_expansion: float,
    min_base_len: int,
    strict_expansion: bool,
) -> dict[str, Any]:
    """Compare every target locale against base_locale."""
    findings: list[dict[str, Any]] = []
    if base_locale not in locales:
        return {
            "status": "fail",
            "format": fmt,
            "base_locale": base_locale,
            "locales": sorted(locales.keys()),
            "total_keys": 0,
            "errors_count": 1,
            "warnings_count": 0,
            "findings": [
                {
                    "severity": "error",
                    "rule": "base_locale_missing",
                    "locale": base_locale,
                    "key": None,
                    "message": f"base locale '{base_locale}' not found in loaded locales",
                }
            ],
        }

    base_map = locales[base_locale]
    base_keys = set(base_map.keys())
    target_locales = sorted(loc for loc in locales if loc != base_locale)

    for loc in target_locales:
        target_map = locales[loc]
        target_keys = set(target_map.keys())

        # Missing keys
        for key in sorted(base_keys - target_keys):
            findings.append(
                {
                    "severity": "error",
                    "rule": "missing_key",
                    "locale": loc,
                    "key": key,
                    "message": f"key '{key}' missing in locale '{loc}'",
                }
            )

        # Orphan keys
        for key in sorted(target_keys - base_keys):
            findings.append(
                {
                    "severity": "error",
                    "rule": "orphan_key",
                    "locale": loc,
                    "key": key,
                    "message": f"orphan key '{key}' in locale '{loc}' not present in base '{base_locale}'",
                }
            )

        # Shared key checks
        for key in sorted(base_keys & target_keys):
            base_val = base_map[key]
            target_val = target_map[key]

            if base_val.strip() and not target_val.strip():
                findings.append(
                    {
                        "severity": "error",
                        "rule": "empty_translation",
                        "locale": loc,
                        "key": key,
                        "message": f"empty translation for '{key}' in locale '{loc}'",
                    }
                )
                continue

            base_specs = extract_format_specifiers(base_val)
            target_specs = extract_format_specifiers(target_val)
            if not _normalize_positional_equivalence(base_specs, target_specs):
                findings.append(
                    {
                        "severity": "error",
                        "rule": "format_mismatch",
                        "locale": loc,
                        "key": key,
                        "message": (
                            f"format specifier mismatch for '{key}' in '{loc}': "
                            f"base={dict(sorted(base_specs.items()))} target={dict(sorted(target_specs.items()))}"
                        ),
                    }
                )

            base_len = len(base_val.strip())
            target_len = len(target_val.strip())
            if base_len >= min_base_len and target_len > 0:
                ratio = target_len / base_len
                if ratio > max_expansion:
                    findings.append(
                        {
                            "severity": "error" if strict_expansion else "warning",
                            "rule": "expansion_risk",
                            "locale": loc,
                            "key": key,
                            "ratio": round(ratio, 2),
                            "base_len": base_len,
                            "target_len": target_len,
                            "message": (
                                f"expansion ratio {ratio:.2f}x exceeds {max_expansion:.2f}x "
                                f"for '{key}' in '{loc}' ({base_len} -> {target_len} chars)"
                            ),
                        }
                    )

    errors_count = sum(1 for item in findings if item["severity"] == "error")
    warnings_count = sum(1 for item in findings if item["severity"] == "warning")

    return {
        "status": "fail" if errors_count > 0 else "pass",
        "format": fmt,
        "base_locale": base_locale,
        "locales": sorted(locales.keys()),
        "total_keys": len(base_keys),
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "findings": findings,
    }


def _print_human(report: dict[str, Any]) -> None:
    print(
        f"status={report['status']} format={report['format']} base={report['base_locale']} "
        f"locales={','.join(report['locales'])} keys={report['total_keys']} "
        f"errors={report['errors_count']} warnings={report['warnings_count']}"
    )
    for finding in report["findings"]:
        print(f"  [{finding['severity'].upper()}] [{finding['locale']}] ({finding['rule']}): {finding['message']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit_i18n_parity.py",
        description="Audit localization parity across .xcstrings, JSON locale files, and Android strings.xml.",
    )
    parser.add_argument("--input", required=True, help="Path to .xcstrings file, JSON locale dir, or Android res dir.")
    parser.add_argument("--base-locale", help="Override reference base locale.")
    parser.add_argument("--max-expansion", type=float, default=1.4, help="Max target/base length ratio (default: 1.4).")
    parser.add_argument("--min-base-len", type=int, default=4, help="Min base length for expansion check (default: 4).")
    parser.add_argument("--strict-expansion", action="store_true", help="Treat expansion risks as errors.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        fmt, detected_base, locales = detect_and_load(Path(args.input))
    except (OSError, ValueError, json.JSONDecodeError, ET.ParseError) as exc:
        err = {"status": "error", "error": f"{type(exc).__name__}: {exc}"}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(err["error"], file=sys.stderr)
        return EXIT_ERROR

    base_locale = args.base_locale or detected_base
    report = audit_parity(
        fmt=fmt,
        base_locale=base_locale,
        locales=locales,
        max_expansion=args.max_expansion,
        min_base_len=args.min_base_len,
        strict_expansion=bool(args.strict_expansion),
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_human(report)
    return EXIT_ERROR if report["errors_count"] > 0 else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
