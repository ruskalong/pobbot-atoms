#!/usr/bin/env python3
"""Read-only multi-site freshness drift auditor (Python 3 stdlib only).

Subcommands:
  validate-registry  Validate a site registry JSON file fail-closed.
  scan               Scan registered sites (and optional live URLs) for drift.

Exit codes:
  0  Pass (or drift reported without --fail-on-drift)
  1  Fail-closed input, schema, symlink, path traversal, or I/O error
  2  Drift detected while --fail-on-drift is enabled
"""

from __future__ import annotations

import argparse
import html.parser
import json
import os
import re
import sys
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path, PurePosixPath
from typing import Any

try:
    import tomllib  # Python 3.11+
except ImportError:  # pragma: no cover - fallback for Python 3.9/3.10
    tomllib = None  # type: ignore[assignment]

EXIT_OK = 0
EXIT_ERROR = 1
EXIT_DRIFT = 2

SUPPORTED_EXTENSIONS = frozenset(
    {".html", ".htm", ".md", ".markdown", ".js", ".mjs", ".cjs", ".ts", ".tsx", ".jsx", ".json"}
)
SKIP_DIRS = frozenset({".git", "node_modules", "__pycache__", ".venv", ".cache"})
SEVERITY_RANK = {"P0": 0, "P1": 1, "P2": 2}
VALID_SEVERITIES = frozenset(SEVERITY_RANK.keys())
MAX_TEXT_FILE_BYTES = 20 * 1024 * 1024
MAX_LIVE_BYTES = 5 * 1024 * 1024
MAX_PREVIEW_LEN = 180

_SECRET_PATTERNS = (
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}"),
    re.compile(r"\b(?:sk|rk|pk)-[A-Za-z0-9_-]{12,}"),
    re.compile(r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}"),
    re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"),
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    re.compile(r"-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----"),
    re.compile(r"(?i)\b(api[_-]?key|access[_-]?token|auth[_-]?token|client[_-]?secret|password|secret|token)\s*([:=])\s*['\"]?([A-Za-z0-9._~+/=-]{8,})['\"]?"),
)


class AuditInputError(Exception):
    """Fail-closed validation, security boundary, or I/O error."""


def redact_secrets(text: str) -> str:
    """Redact common credential and token shapes before emitting previews."""
    redacted = text
    for idx, pat in enumerate(_SECRET_PATTERNS):
        if idx == len(_SECRET_PATTERNS) - 1:
            redacted = pat.sub(r"\1\2[REDACTED]", redacted)
        else:
            redacted = pat.sub("[REDACTED]", redacted)
    return redacted


def _make_preview(line: str) -> str:
    cleaned = redact_secrets(line.strip())
    if len(cleaned) > MAX_PREVIEW_LEN:
        return cleaned[: MAX_PREVIEW_LEN - 3] + "..."
    return cleaned


def _has_traversal_segment(raw_path: str) -> bool:
    normalized = raw_path.replace("\\", "/")
    if "\x00" in normalized:
        return True
    parts = PurePosixPath(normalized).parts
    return ".." in parts


def _assert_not_symlink(path: Path, label: str) -> None:
    if os.path.islink(path):
        raise AuditInputError(f"Symlink rejected for {label}: {path}")


def _assert_within(child: Path, parent: Path, label: str) -> None:
    try:
        child.resolve().relative_to(parent.resolve())
    except ValueError as exc:
        raise AuditInputError(f"Path escapes root directory for {label}: {child}") from exc


def _check_relative_no_symlinks(root: Path, rel_parts: tuple[str, ...], label: str) -> Path:
    current = root
    for part in rel_parts:
        current = current / part
        _assert_not_symlink(current, label)
    return current


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern supporting ** across zero or more directories."""
    norm = pattern.replace("\\", "/").lstrip("./")
    if not norm:
        return re.compile(r"^$")
    out = ["^"]
    i = 0
    n = len(norm)
    while i < n:
        ch = norm[i]
        if ch == "*":
            if i + 1 < n and norm[i + 1] == "*":
                if i + 2 < n and norm[i + 2] == "/":
                    out.append("(?:.*/)?")
                    i += 3
                else:
                    out.append(".*")
                    i += 2
            else:
                out.append("[^/]*")
                i += 1
        elif ch == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(ch))
            i += 1
    out.append("$")
    return re.compile("".join(out))


def _matches_any_glob(rel_posix: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(pat.match(rel_posix) for pat in patterns)


def _normalize_severity(raw: Any, default: str) -> str:
    if raw is None:
        return default
    sev = str(raw).upper()
    if sev not in VALID_SEVERITIES:
        raise AuditInputError(f"Invalid severity '{raw}'; expected one of P0, P1, P2.")
    return sev


def _parse_minimal_toml(text: str) -> dict[str, Any]:
    """Minimal stdlib TOML fallback for simple key/value tables (Python < 3.11)."""
    root: dict[str, Any] = {}
    current = root
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            target = root
            for part in section.split("."):
                key = part.strip()
                nxt = target.get(key)
                if not isinstance(nxt, dict):
                    nxt = {}
                    target[key] = nxt
                target = nxt
            current = target
            continue
        if "=" in line:
            k, v = line.split("=", 1)
            key = k.strip()
            val = v.strip().split(" #", 1)[0].strip()
            if (val.startswith('"') and val.endswith('"')) or (val.startswith("'") and val.endswith("'")):
                current[key] = val[1:-1]
            elif val.isdigit():
                current[key] = int(val)
            else:
                current[key] = val
    return root


def _lookup_dotted(data: dict[str, Any], dotted_key: str) -> Any:
    current: Any = data
    for part in dotted_key.split("."):
        if not isinstance(current, dict) or part not in current:
            return None
        current = current[part]
    return current


def _resolve_truth_file(raw_path: str, site_root: Path, registry_dir: Path) -> Path:
    if not isinstance(raw_path, str) or not raw_path.strip():
        raise AuditInputError("truth_file must be a non-empty string.")
    if _has_traversal_segment(raw_path):
        raise AuditInputError(f"Path traversal ('..') rejected in truth_file: {raw_path}")
    candidate = Path(raw_path)
    if candidate.is_absolute():
        _assert_not_symlink(candidate, "truth_file")
        if not candidate.is_file():
            raise AuditInputError(f"truth_file not found: {candidate}")
        return candidate

    site_candidate = site_root / candidate
    reg_candidate = registry_dir / candidate
    _assert_not_symlink(site_candidate, "truth_file")
    _assert_not_symlink(reg_candidate, "truth_file")
    if site_candidate.is_file():
        return site_candidate
    if reg_candidate.is_file():
        return reg_candidate
    raise AuditInputError(f"truth_file not found relative to site or registry: {raw_path}")


def _read_truth_value(truth_path: Path, truth_key: str) -> str:
    suffix = truth_path.suffix.lower()
    raw = truth_path.read_text(encoding="utf-8")
    if suffix == ".json":
        parsed = json.loads(raw)
        if not isinstance(parsed, dict):
            raise AuditInputError(f"truth_file JSON root must be an object: {truth_path}")
        value = _lookup_dotted(parsed, truth_key or "version")
    elif suffix == ".toml":
        if tomllib is not None:
            parsed = tomllib.loads(raw)
        else:
            parsed = _parse_minimal_toml(raw)
        value = _lookup_dotted(parsed, truth_key or "package.version")
    else:
        raise AuditInputError(f"Unsupported truth_file format '{suffix}': {truth_path}")

    if value is None or isinstance(value, (dict, list)):
        raise AuditInputError(f"Key '{truth_key}' not found (or non-scalar) in truth_file: {truth_path}")
    return str(value)


def _load_and_validate_registry(registry_path: Path) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    _assert_not_symlink(registry_path, "registry")
    if not registry_path.exists():
        raise AuditInputError(f"Registry file not found: {registry_path}")
    if not registry_path.is_file():
        raise AuditInputError(f"Registry path is not a regular file: {registry_path}")

    try:
        raw_text = registry_path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AuditInputError(f"Failed to read registry file: {exc}") from exc

    try:
        data = json.loads(raw_text)
    except json.JSONDecodeError as exc:
        raise AuditInputError(f"Invalid JSON in registry file: {exc}") from exc

    if not isinstance(data, dict):
        raise AuditInputError("Registry JSON root must be an object.")

    facts = data.get("facts")
    if not isinstance(facts, dict):
        raise AuditInputError("Registry must include an object 'facts'.")
    for list_key in ("active_repos", "retired_terms", "required_links"):
        if list_key in facts and not isinstance(facts[list_key], list):
            raise AuditInputError(f"facts.{list_key} must be an array.")
    for map_key in ("versions", "counts"):
        if map_key in facts and not isinstance(facts[map_key], dict):
            raise AuditInputError(f"facts.{map_key} must be an object.")

    sites = data.get("sites")
    if not isinstance(sites, list) or not sites:
        raise AuditInputError("Registry 'sites' must be a non-empty array.")

    registry_dir = registry_path.resolve().parent
    seen_ids: set[str] = set()
    validated_sites: list[dict[str, Any]] = []

    for idx, site in enumerate(sites):
        if not isinstance(site, dict):
            raise AuditInputError(f"sites[{idx}] must be an object.")
        site_id = site.get("id")
        if not isinstance(site_id, str) or not site_id.strip():
            raise AuditInputError(f"sites[{idx}].id must be a non-empty string.")
        if site_id in seen_ids:
            raise AuditInputError(f"Duplicate site id: {site_id}")
        seen_ids.add(site_id)

        for req_str in ("domain", "root_dir", "owner_agent", "verifier_agent"):
            val = site.get(req_str)
            if not isinstance(val, str) or not val.strip():
                raise AuditInputError(f"sites[{idx}].{req_str} must be a non-empty string.")

        raw_root = site["root_dir"]
        if _has_traversal_segment(raw_root):
            raise AuditInputError(f"Path traversal ('..') rejected in root_dir for site '{site_id}': {raw_root}")

        root_candidate = Path(raw_root) if Path(raw_root).is_absolute() else (registry_dir / raw_root)
        _assert_not_symlink(root_candidate, f"site '{site_id}' root_dir")
        if not root_candidate.exists() or not root_candidate.is_dir():
            raise AuditInputError(f"root_dir does not exist or is not a directory for site '{site_id}': {root_candidate}")

        globs = site.get("glob_include", ["**/*.html", "**/*.md", "**/*.js", "**/*.ts", "**/*.json"])
        if not isinstance(globs, list) or not globs or not all(isinstance(g, str) and g.strip() for g in globs):
            raise AuditInputError(f"sites[{idx}].glob_include must be a non-empty array of strings.")
        for g in globs:
            if _has_traversal_segment(g):
                raise AuditInputError(f"Path traversal ('..') rejected in glob_include for site '{site_id}': {g}")

        if "live_url" in site and site["live_url"] is not None:
            if not isinstance(site["live_url"], str) or not site["live_url"].strip():
                raise AuditInputError(f"sites[{idx}].live_url must be a non-empty string when provided.")

        for check_field in ("version_checks", "count_checks"):
            checks = site.get(check_field, [])
            if not isinstance(checks, list):
                raise AuditInputError(f"sites[{idx}].{check_field} must be an array.")
            for c_idx, chk in enumerate(checks):
                if not isinstance(chk, dict):
                    raise AuditInputError(f"sites[{idx}].{check_field}[{c_idx}] must be an object.")
                pattern = chk.get("pattern")
                if not isinstance(pattern, str) or not pattern:
                    raise AuditInputError(f"sites[{idx}].{check_field}[{c_idx}].pattern must be a non-empty string.")
                try:
                    re.compile(pattern)
                except re.error as exc:
                    raise AuditInputError(
                        f"Invalid regex in {site_id}.{check_field}[{c_idx}].pattern: {exc}"
                    ) from exc
                _normalize_severity(chk.get("severity"), "P0" if check_field == "version_checks" else "P1")
                if "truth_file" in chk and chk["truth_file"] is not None:
                    _resolve_truth_file(str(chk["truth_file"]), root_candidate, registry_dir)

        meta = site.get("meta_checks")
        if meta is not None:
            if not isinstance(meta, dict):
                raise AuditInputError(f"sites[{idx}].meta_checks must be an object.")
            meta_file = meta.get("file", "index.html")
            if not isinstance(meta_file, str) or not meta_file.strip():
                raise AuditInputError(f"sites[{idx}].meta_checks.file must be a non-empty string.")
            if _has_traversal_segment(meta_file) or Path(meta_file).is_absolute():
                raise AuditInputError(f"Invalid meta_checks.file for site '{site_id}': {meta_file}")

        validated_sites.append(
            {
                "id": site_id,
                "domain": site["domain"],
                "root_dir": str(root_candidate.resolve()),
                "root_path": root_candidate,
                "glob_include": list(globs),
                "owner_agent": site["owner_agent"],
                "verifier_agent": site["verifier_agent"],
                "style_ref": str(site.get("style_ref", "")),
                "live_url": site.get("live_url"),
                "raw": site,
            }
        )

    return data, validated_sites


def _normalize_retired_terms(raw_terms: list[Any]) -> list[dict[str, Any]]:
    normalized: list[dict[str, Any]] = []
    seen: set[tuple[str, bool]] = set()
    for item in raw_terms:
        if isinstance(item, str):
            term = item.strip()
            if not term:
                continue
            entry = {"term": term, "replacement": "", "severity": "P0", "case_sensitive": False}
        elif isinstance(item, dict):
            term = str(item.get("term", "")).strip()
            if not term:
                raise AuditInputError("Retired term object must include a non-empty 'term'.")
            entry = {
                "term": term,
                "replacement": str(item.get("replacement", "")).strip(),
                "severity": _normalize_severity(item.get("severity"), "P0"),
                "case_sensitive": bool(item.get("case_sensitive", False)),
            }
        else:
            raise AuditInputError("retired_terms entries must be strings or objects.")
        dedup_key = (entry["term"] if entry["case_sensitive"] else entry["term"].lower(), entry["case_sensitive"])
        if dedup_key not in seen:
            seen.add(dedup_key)
            normalized.append(entry)
    return normalized


class _MetaHTMLParser(html.parser.HTMLParser):
    """Extract <title>, og:title, and og:description with line numbers."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._in_title = False
        self._title_parts: list[str] = []
        self.title: str | None = None
        self.title_line: int = 0
        self.og_title: str | None = None
        self.og_title_line: int = 0
        self.og_description: str | None = None
        self.og_description_line: int = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lower = tag.lower()
        line = self.getpos()[0]
        if lower == "title" and self.title is None:
            self._in_title = True
            self._title_parts = []
            self.title_line = line
        elif lower == "meta":
            attr_map = {k.lower(): (v or "") for k, v in attrs}
            key = (attr_map.get("property") or attr_map.get("name") or "").strip().lower()
            content = attr_map.get("content")
            if content is None:
                return
            if key == "og:title" and self.og_title is None:
                self.og_title = content.strip()
                self.og_title_line = line
            elif key == "og:description" and self.og_description is None:
                self.og_description = content.strip()
                self.og_description_line = line

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() == "title" and self._in_title:
            self._in_title = False
            self.title = "".join(self._title_parts).strip()

    def handle_data(self, data: str) -> None:
        if self._in_title:
            self._title_parts.append(data)


def _collect_site_files(site_root: Path, globs: list[str]) -> list[tuple[str, Path]]:
    """Deterministically collect matching non-symlink files inside site_root."""
    _assert_not_symlink(site_root, "site root_dir")
    root_resolved = site_root.resolve()
    patterns = [_glob_to_regex(g) for g in globs]
    matched: list[tuple[str, Path]] = []

    for dirpath, dirnames, filenames in os.walk(site_root, followlinks=False):
        current_dir = Path(dirpath)
        kept_dirs: list[str] = []
        for dname in sorted(dirnames):
            if dname in SKIP_DIRS:
                continue
            dpath = current_dir / dname
            if os.path.islink(dpath):
                raise AuditInputError(f"Symlink directory rejected inside site root: {dpath}")
            kept_dirs.append(dname)
        dirnames[:] = kept_dirs

        for fname in sorted(filenames):
            fpath = current_dir / fname
            if os.path.islink(fpath):
                raise AuditInputError(f"Symlink file rejected inside site root: {fpath}")
            rel_posix = fpath.relative_to(site_root).as_posix()
            if not _matches_any_glob(rel_posix, patterns):
                continue
            if fpath.suffix.lower() not in SUPPORTED_EXTENSIONS:
                continue
            _assert_within(fpath, root_resolved, f"site file {rel_posix}")
            matched.append((rel_posix, fpath))

    matched.sort(key=lambda item: item[0])
    return matched


def _new_finding(
    *,
    severity: str,
    rule: str,
    site: dict[str, Any],
    file_label: str,
    line: int,
    message: str,
    found: str = "",
    expected: str = "",
    preview: str = "",
) -> dict[str, Any]:
    location = f"{file_label}:{line}" if line > 0 else file_label
    finding: dict[str, Any] = {
        "severity": severity,
        "rule": rule,
        "site_id": site["id"],
        "domain": site["domain"],
        "owner_agent": site["owner_agent"],
        "verifier_agent": site["verifier_agent"],
        "file": file_label,
        "line": line,
        "location": location,
        "message": redact_secrets(message),
    }
    if found:
        finding["found"] = redact_secrets(found)
    if expected:
        finding["expected"] = redact_secrets(expected)
    if preview:
        finding["preview"] = redact_secrets(preview)
    return finding


def _check_meta_content(
    *,
    html_text: str,
    meta_cfg: dict[str, Any],
    site: dict[str, Any],
    file_label: str,
    live: bool = False,
) -> list[dict[str, Any]]:
    parser = _MetaHTMLParser()
    parser.feed(html_text)
    findings: list[dict[str, Any]] = []
    prefix = "live_" if live else ""

    specs = (
        ("title", parser.title, parser.title_line, "title_contains", "title_excludes", f"{prefix}stale_meta_title"),
        ("og:title", parser.og_title, parser.og_title_line, "og_title_contains", "og_title_excludes", f"{prefix}stale_og_title"),
        (
            "og:description",
            parser.og_description,
            parser.og_description_line,
            "og_description_contains",
            "og_description_excludes",
            f"{prefix}stale_og_description",
        ),
    )

    for label, value, line, inc_key, exc_key, rule in specs:
        must_include = meta_cfg.get(inc_key, [])
        must_exclude = meta_cfg.get(exc_key, [])
        if not must_include and not must_exclude:
            continue
        if value is None:
            findings.append(
                _new_finding(
                    severity="P1",
                    rule="live_meta_drift" if live else "missing_meta_tag",
                    site=site,
                    file_label=file_label,
                    line=1,
                    message=f"Missing required meta element '{label}'.",
                    expected=label,
                )
            )
            continue
        lower_val = value.lower()
        for needle in must_include:
            if str(needle).lower() not in lower_val:
                findings.append(
                    _new_finding(
                        severity="P1",
                        rule="live_meta_drift" if live else rule,
                        site=site,
                        file_label=file_label,
                        line=line,
                        message=f"Meta '{label}' is missing expected text '{needle}'.",
                        found=value,
                        expected=str(needle),
                        preview=_make_preview(value),
                    )
                )
        for forbidden in must_exclude:
            if str(forbidden).lower() in lower_val:
                findings.append(
                    _new_finding(
                        severity="P1",
                        rule="live_meta_drift" if live else rule,
                        site=site,
                        file_label=file_label,
                        line=line,
                        message=f"Meta '{label}' contains excluded text '{forbidden}'.",
                        found=value,
                        expected=f"exclude:{forbidden}",
                        preview=_make_preview(value),
                    )
                )
    return findings


def _resolve_expected_value(
    check: dict[str, Any],
    facts_map: dict[str, Any],
    map_name: str,
    site_root: Path,
    registry_dir: Path,
) -> tuple[str, str]:
    truth_file = check.get("truth_file")
    if truth_file:
        tpath = _resolve_truth_file(str(truth_file), site_root, registry_dir)
        tkey = str(check.get("truth_key") or ("package.version" if tpath.suffix.lower() == ".toml" else "version"))
        return _read_truth_value(tpath, tkey), f"{truth_file}:{tkey}"
    key = check.get("key")
    if not isinstance(key, str) or key not in facts_map:
        raise AuditInputError(f"Key '{key}' missing from facts.{map_name}.")
    return str(facts_map[key]), f"facts.{map_name}.{key}"


def _scan_retired_terms_in_lines(
    lines: list[str],
    retired_terms: list[dict[str, Any]],
    site: dict[str, Any],
    file_label: str,
    *,
    live: bool = False,
) -> list[dict[str, Any]]:
    findings: list[dict[str, Any]] = []
    rule = "live_retired_term" if live else "retired_term"
    for line_no, line in enumerate(lines, start=1):
        lower_line = line.lower()
        for entry in retired_terms:
            term = entry["term"]
            hit = (term in line) if entry["case_sensitive"] else (term.lower() in lower_line)
            if hit:
                replacement = entry["replacement"]
                msg = f"Retired term '{term}' found."
                if replacement:
                    msg += f" Replace with '{replacement}'."
                findings.append(
                    _new_finding(
                        severity=entry["severity"],
                        rule=rule,
                        site=site,
                        file_label=file_label,
                        line=line_no,
                        message=msg,
                        found=term,
                        expected=replacement,
                        preview=_make_preview(line),
                    )
                )
    return findings


def _check_live_url(
    site: dict[str, Any],
    retired_terms: list[dict[str, Any]],
    timeout: float,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    url = site.get("live_url")
    if not url:
        return {"site_id": site["id"], "url": None, "checked": False, "status_code": None}, []

    parsed = urllib.parse.urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise AuditInputError(f"Unsupported or invalid live_url scheme for site '{site['id']}': {url}")

    req = urllib.request.Request(
        url,
        method="GET",
        headers={"User-Agent": "site-freshness-audit/1.0 (+read-only)"},
    )
    findings: list[dict[str, Any]] = []
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            status_code = int(getattr(resp, "status", 200))
            body_bytes = resp.read(MAX_LIVE_BYTES)
            charset = resp.headers.get_content_charset() or "utf-8"
            body = body_bytes.decode(charset, errors="replace")
    except urllib.error.HTTPError as exc:
        status_code = int(exc.code)
        findings.append(
            _new_finding(
                severity="P0",
                rule="live_http_error",
                site=site,
                file_label=url,
                line=0,
                message=f"Live URL returned HTTP {status_code} (expected 200).",
                found=str(status_code),
                expected="200",
            )
        )
        return {"site_id": site["id"], "url": url, "checked": True, "status_code": status_code, "ok": False}, findings
    except (urllib.error.URLError, OSError, TimeoutError) as exc:
        findings.append(
            _new_finding(
                severity="P0",
                rule="live_http_error",
                site=site,
                file_label=url,
                line=0,
                message=f"Live URL fetch failed: {exc}",
                expected="200",
            )
        )
        return {"site_id": site["id"], "url": url, "checked": True, "status_code": None, "ok": False}, findings

    if status_code != 200:
        findings.append(
            _new_finding(
                severity="P0",
                rule="live_http_error",
                site=site,
                file_label=url,
                line=0,
                message=f"Live URL returned HTTP {status_code} (expected 200).",
                found=str(status_code),
                expected="200",
            )
        )

    findings.extend(_scan_retired_terms_in_lines(body.splitlines(), retired_terms, site, url, live=True))
    meta_cfg = site["raw"].get("meta_checks")
    if isinstance(meta_cfg, dict):
        findings.extend(_check_meta_content(html_text=body, meta_cfg=meta_cfg, site=site, file_label=url, live=True))

    return {
        "site_id": site["id"],
        "url": url,
        "checked": True,
        "status_code": status_code,
        "ok": status_code == 200 and not findings,
    }, findings


def _scan_site(
    site: dict[str, Any],
    facts: dict[str, Any],
    registry_dir: Path,
    check_live: bool,
    timeout: float,
) -> tuple[int, list[dict[str, Any]], dict[str, Any] | None]:
    site_root = site["root_path"]
    raw_site = site["raw"]
    files = _collect_site_files(site_root, site["glob_include"])

    retired_terms = _normalize_retired_terms(
        list(facts.get("retired_terms", [])) + list(raw_site.get("retired_terms", []))
    )

    required_links: list[str] = []
    for link in list(facts.get("required_links", [])) + list(raw_site.get("required_links", [])):
        if isinstance(link, str) and link.strip() and link not in required_links:
            required_links.append(link.strip())

    version_specs: list[dict[str, Any]] = []
    for chk in raw_site.get("version_checks", []):
        expected, source = _resolve_expected_value(chk, facts.get("versions", {}), "versions", site_root, registry_dir)
        version_specs.append(
            {
                "id": str(chk.get("id", chk.get("key", "version"))),
                "regex": re.compile(chk["pattern"]),
                "expected": expected,
                "source": source,
                "severity": _normalize_severity(chk.get("severity"), "P0"),
            }
        )

    count_specs: list[dict[str, Any]] = []
    for chk in raw_site.get("count_checks", []):
        expected, source = _resolve_expected_value(chk, facts.get("counts", {}), "counts", site_root, registry_dir)
        count_specs.append(
            {
                "id": str(chk.get("id", chk.get("key", "count"))),
                "regex": re.compile(chk["pattern"]),
                "expected": expected.replace(",", ""),
                "source": source,
                "severity": _normalize_severity(chk.get("severity"), "P1"),
            }
        )

    findings: list[dict[str, Any]] = []
    found_links: set[str] = set()
    file_texts: dict[str, str] = {}

    for rel_posix, fpath in files:
        size = fpath.stat().st_size
        if size > MAX_TEXT_FILE_BYTES:
            raise AuditInputError(f"File exceeds {MAX_TEXT_FILE_BYTES} bytes limit: {fpath}")
        try:
            text = fpath.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            raise AuditInputError(f"Failed to read file {fpath}: {exc}") from exc

        file_texts[rel_posix] = text
        lines = text.splitlines()

        findings.extend(_scan_retired_terms_in_lines(lines, retired_terms, site, rel_posix))

        for link in required_links:
            if link in text:
                found_links.add(link)

        for line_no, line in enumerate(lines, start=1):
            for spec in version_specs:
                for match in spec["regex"].finditer(line):
                    found_val = match.group(1) if match.lastindex else match.group(0)
                    if found_val != spec["expected"]:
                        findings.append(
                            _new_finding(
                                severity=spec["severity"],
                                rule="stale_version",
                                site=site,
                                file_label=rel_posix,
                                line=line_no,
                                message=(
                                    f"Version drift for '{spec['id']}': found '{found_val}', "
                                    f"expected '{spec['expected']}' ({spec['source']})."
                                ),
                                found=found_val,
                                expected=spec["expected"],
                                preview=_make_preview(line),
                            )
                        )
            for spec in count_specs:
                for match in spec["regex"].finditer(line):
                    raw_found = match.group(1) if match.lastindex else match.group(0)
                    norm_found = raw_found.replace(",", "")
                    if norm_found != spec["expected"]:
                        findings.append(
                            _new_finding(
                                severity=spec["severity"],
                                rule="stale_count",
                                site=site,
                                file_label=rel_posix,
                                line=line_no,
                                message=(
                                    f"Count drift for '{spec['id']}': found '{norm_found}', "
                                    f"expected '{spec['expected']}' ({spec['source']})."
                                ),
                                found=norm_found,
                                expected=spec["expected"],
                                preview=_make_preview(line),
                            )
                        )

    for link in required_links:
        if link not in found_links:
            findings.append(
                _new_finding(
                    severity="P1",
                    rule="missing_required_link",
                    site=site,
                    file_label=site["id"],
                    line=0,
                    message=f"Required cross-site link not found in scanned files: {link}",
                    expected=link,
                )
            )

    meta_cfg = raw_site.get("meta_checks")
    if isinstance(meta_cfg, dict):
        meta_rel = str(meta_cfg.get("file", "index.html")).replace("\\", "/")
        meta_path = _check_relative_no_symlinks(site_root, PurePosixPath(meta_rel).parts, "meta_checks.file")
        if meta_rel in file_texts:
            meta_html = file_texts[meta_rel]
        elif meta_path.is_file():
            _assert_within(meta_path, site_root, "meta_checks.file")
            meta_html = meta_path.read_text(encoding="utf-8", errors="replace")
        else:
            raise AuditInputError(f"meta_checks.file not found for site '{site['id']}': {meta_rel}")
        findings.extend(_check_meta_content(html_text=meta_html, meta_cfg=meta_cfg, site=site, file_label=meta_rel))

    live_result: dict[str, Any] | None = None
    if check_live:
        live_result, live_findings = _check_live_url(site, retired_terms, timeout)
        findings.extend(live_findings)

    return len(files), findings, live_result


def _build_dispatch_plan(
    sites: list[dict[str, Any]],
    findings: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    by_site: dict[str, list[dict[str, Any]]] = {s["id"]: [] for s in sites}
    for f in findings:
        by_site[f["site_id"]].append(f)

    plan: list[dict[str, Any]] = []
    by_owner: dict[str, dict[str, Any]] = {}
    for s in sites:
        s_findings = by_site[s["id"]]
        p0 = sum(1 for f in s_findings if f["severity"] == "P0")
        p1 = sum(1 for f in s_findings if f["severity"] == "P1")
        p2 = sum(1 for f in s_findings if f["severity"] == "P2")
        highest = "P0" if p0 else ("P1" if p1 else ("P2" if p2 else "none"))
        plan.append(
            {
                "site_id": s["id"],
                "domain": s["domain"],
                "owner_agent": s["owner_agent"],
                "verifier_agent": s["verifier_agent"],
                "style_ref": s["style_ref"],
                "status": "drift" if s_findings else "pass",
                "p0_count": p0,
                "p1_count": p1,
                "p2_count": p2,
                "findings_count": len(s_findings),
                "highest_severity": highest,
                "findings": s_findings,
            }
        )

        owner = s["owner_agent"]
        bucket = by_owner.setdefault(
            owner,
            {
                "owner_agent": owner,
                "sites": [],
                "verifier_agents": [],
                "p0_count": 0,
                "p1_count": 0,
                "p2_count": 0,
                "findings_count": 0,
            },
        )
        bucket["sites"].append(s["id"])
        if s["verifier_agent"] not in bucket["verifier_agents"]:
            bucket["verifier_agents"].append(s["verifier_agent"])
        bucket["p0_count"] += p0
        bucket["p1_count"] += p1
        bucket["p2_count"] += p2
        bucket["findings_count"] += len(s_findings)

    return plan, by_owner


def _emit(payload: dict[str, Any], as_json: bool) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, ensure_ascii=False))
        return
    status = payload.get("status", "unknown").upper()
    print(f"[{status}] {payload.get('command', '')}")
    for err in payload.get("errors", []):
        print(f"  ERROR: {err}")
    for finding in payload.get("findings", []):
        print(f"  [{finding['severity']}] {finding['site_id']} {finding['location']} ({finding['rule']}): {finding['message']}")


class _FailClosedParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:  # type: ignore[override]
        raise AuditInputError(message)


def _build_parser() -> argparse.ArgumentParser:
    parser = _FailClosedParser(
        prog="audit_site_freshness.py",
        description="Read-only multi-site freshness drift auditor with --json output.",
    )
    parser.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")
    subparsers = parser.add_subparsers(dest="command", required=True)

    p_val = subparsers.add_parser(
        "validate-registry",
        help="Validate a site registry JSON file, rejecting symlinks and path traversal.",
    )
    p_val.add_argument("--registry", required=True, help="Path to sites-registry.json.")
    p_val.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")

    p_scan = subparsers.add_parser(
        "scan",
        help="Scan registered sites for retired terms, stale versions/counts, missing links, and meta drift.",
    )
    p_scan.add_argument("--registry", required=True, help="Path to sites-registry.json.")
    p_scan.add_argument("--site", help="Restrict scan to a single site id.")
    p_scan.add_argument("--check-live", action="store_true", help="Perform read-only HTTP GET checks on live_url.")
    p_scan.add_argument("--fail-on-drift", action="store_true", help="Exit with code 2 when drift is detected.")
    p_scan.add_argument("--timeout", type=float, default=10.0, help="HTTP timeout in seconds for --check-live.")
    p_scan.add_argument("--json", action="store_true", help="Emit structured JSON output on stdout.")
    return parser


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in raw_argv
    command = raw_argv[0] if raw_argv and raw_argv[0] in ("validate-registry", "scan") else ""

    parser = _build_parser()
    try:
        args = parser.parse_args(raw_argv)
        as_json = bool(args.json)
        command = args.command
        registry_path = Path(args.registry)

        data, sites = _load_and_validate_registry(registry_path)

        if command == "validate-registry":
            payload = {
                "status": "pass",
                "command": "validate-registry",
                "registry": str(registry_path),
                "read_only": True,
                "mutations": 0,
                "sites_count": len(sites),
                "errors_count": 0,
                "errors": [],
                "sites": [
                    {
                        "id": s["id"],
                        "domain": s["domain"],
                        "root_dir": s["root_dir"],
                        "owner_agent": s["owner_agent"],
                        "verifier_agent": s["verifier_agent"],
                        "style_ref": s["style_ref"],
                        "live_url": s["live_url"],
                        "valid": True,
                    }
                    for s in sites
                ],
            }
            _emit(payload, as_json)
            return EXIT_OK

        if args.timeout <= 0:
            raise AuditInputError("--timeout must be a positive number.")

        selected_sites = sites
        if args.site:
            selected_sites = [s for s in sites if s["id"] == args.site]
            if not selected_sites:
                raise AuditInputError(f"Unknown site id: {args.site}")

        registry_dir = registry_path.resolve().parent
        total_files = 0
        all_findings: list[dict[str, Any]] = []
        live_results: list[dict[str, Any]] = []

        for site in selected_sites:
            file_count, site_findings, live_res = _scan_site(
                site=site,
                facts=data["facts"],
                registry_dir=registry_dir,
                check_live=bool(args.check_live),
                timeout=float(args.timeout),
            )
            total_files += file_count
            all_findings.extend(site_findings)
            if live_res is not None:
                live_results.append(live_res)

        all_findings.sort(
            key=lambda f: (
                SEVERITY_RANK.get(f["severity"], 9),
                f["site_id"],
                f["file"],
                f["line"],
                f["rule"],
                f["message"],
            )
        )
        dispatch_plan, dispatch_by_owner = _build_dispatch_plan(selected_sites, all_findings)
        p0_count = sum(1 for f in all_findings if f["severity"] == "P0")
        p1_count = sum(1 for f in all_findings if f["severity"] == "P1")
        p2_count = sum(1 for f in all_findings if f["severity"] == "P2")
        drift_detected = bool(all_findings)

        payload = {
            "status": "drift" if drift_detected else "pass",
            "command": "scan",
            "registry": str(registry_path),
            "read_only": True,
            "mutations": 0,
            "summary": {
                "sites_scanned": len(selected_sites),
                "files_scanned": total_files,
                "findings_count": len(all_findings),
                "p0_count": p0_count,
                "p1_count": p1_count,
                "p2_count": p2_count,
                "drift_detected": drift_detected,
                "live_checked": bool(args.check_live),
            },
            "errors_count": 0,
            "errors": [],
            "findings": all_findings,
            "dispatch_plan": dispatch_plan,
            "dispatch_by_owner": dispatch_by_owner,
            "live_results": live_results,
        }
        _emit(payload, as_json)
        if drift_detected and args.fail_on_drift:
            return EXIT_DRIFT
        return EXIT_OK

    except AuditInputError as exc:
        err_payload = {
            "status": "fail",
            "command": command or "error",
            "read_only": True,
            "mutations": 0,
            "errors_count": 1,
            "errors": [str(exc)],
            "findings": [],
        }
        _emit(err_payload, as_json)
        return EXIT_ERROR


if __name__ == "__main__":
    raise SystemExit(main())
