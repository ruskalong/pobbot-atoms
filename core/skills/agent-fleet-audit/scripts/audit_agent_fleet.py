#!/usr/bin/env python3
"""Audit agent markdown definitions for frontmatter, byte budgets, naming, tool drift, and PII."""

from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path
from typing import Any

EXIT_OK = 0
EXIT_ERROR = 1

VALID_PREFIXES = ("dev", "qa", "review", "design", "data", "find", "note", "ops", "team")
_AGENT_NAME_RE = re.compile(
    r"^(?:dev|qa|review|design|data|find|note|ops|team)-[a-z0-9]+(?:-[a-z0-9]+)*$"
)
_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")
_HOME_PATH_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_])/(?:Users|home)/[A-Za-z0-9._-]+|"
    r"(?<![A-Za-z0-9_])[A-Za-z]:[\\/]Users[\\/][A-Za-z0-9._-]+"
    r")"
)
_EMAIL_RE = re.compile(r"\b([A-Za-z0-9._%+-]+@([A-Za-z0-9.-]+\.[A-Za-z]{2,}))\b")
_PRIVATE_IP_RE = re.compile(
    r"(?<![0-9.])(?:"
    r"192\.168\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"10\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)|"
    r"172\.(?:1[6-9]|2\d|3[01])\.(?:25[0-5]|2[0-4]\d|1?\d?\d)\.(?:25[0-5]|2[0-4]\d|1?\d?\d)"
    r")(?![0-9.])"
)
_PHONE_RE = re.compile(
    r"(?:"
    r"(?<![0-9-])\+86[\s-]?1[3-9]\d[\s-]?\d{4}[\s-]?\d{4}(?![0-9])|"
    r"(?<![A-Za-z0-9_.-])1[3-9]\d{9}(?![A-Za-z0-9_.-])"
    r")"
)
_SECRET_PREFIX_RE = re.compile(
    r"(?:"
    r"(?<![A-Za-z0-9_-])sk-(?:proj-|live-|test-|ant-)?[A-Za-z0-9_-]{12,}|"
    r"(?<![A-Za-z0-9_-])ghp_[A-Za-z0-9]{12,}|"
    r"(?<![A-Za-z0-9_-])github_pat_[A-Za-z0-9_]{12,}|"
    r"(?<![A-Za-z0-9_-])(?:AKIA|ASIA)[0-9A-Z]{12,}|"
    r"(?<![A-Za-z0-9_-])xox[baprs]-[A-Za-z0-9-]{10,}|"
    r"-----BEGIN\s+[A-Z0-9 ]*PRIVATE\s+KEY-----"
    r")"
)
_EXAMPLE_DOMAINS = frozenset({"example.com", "example.org", "example.net"})

_RO_PREFIXES = ("review-", "qa-", "design-")
_WRITE_TOOL_EXACT = frozenset(
    {
        "write",
        "edit",
        "multiedit",
        "write_file",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
        "create_file",
        "delete_file",
        "rm_file",
        "patch",
        "apply_patch",
        "notebookedit",
        "notebook_edit",
        "write_to_file",
        "save_file",
    }
)
_WRITE_TOOL_PARTS = ("write_file", "edit_file", "delete_file", "create_file", "apply_patch", "multi_edit", "git_push")


def _redact_home_path(matched: str) -> str:
    if matched.startswith("/Users/"):
        return "/Users/[REDACTED_USER]"
    if matched.startswith("/home/"):
        return "/home/[REDACTED_USER]"
    drive = matched[:2]
    return f"{drive}\\Users\\[REDACTED_USER]"


def _unquote_double(raw: str) -> str | None:
    if len(raw) < 2 or not (raw.startswith('"') and raw.endswith('"')):
        return None
    inner = raw[1:-1]
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return inner.replace('\\"', '"').replace("\\\\", "\\")


def _is_quoted(raw: str) -> bool:
    return (
        len(raw) >= 2
        and ((raw.startswith('"') and raw.endswith('"')) or (raw.startswith("'") and raw.endswith("'")))
    )


def _strip_yaml_comment_unquoted(value: str) -> str:
    if _is_quoted(value):
        return value
    idx = value.find(" #")
    if idx != -1:
        return value[:idx].rstrip()
    return value


def parse_frontmatter(text: str) -> tuple[dict[str, Any] | None, list[str]]:
    """Parse minimal YAML frontmatter without external dependencies."""
    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        return None, ["missing opening YAML frontmatter delimiter '---'"]

    end_idx: int | None = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end_idx = i
            break
    if end_idx is None:
        return None, ["missing closing YAML frontmatter delimiter '---'"]

    fields: dict[str, str] = {}
    lists: dict[str, list[str]] = {}
    errors: list[str] = []
    current_list_key: str | None = None

    for line_no, raw_line in enumerate(lines[1:end_idx], start=2):
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line.startswith((" ", "\t")) and stripped.startswith("- "):
            if current_list_key is not None:
                item = stripped[2:].strip().strip('"').strip("'")
                if item:
                    lists.setdefault(current_list_key, []).append(item)
            continue
        current_list_key = None
        if ":" not in raw_line:
            errors.append(f"line {line_no}: malformed frontmatter entry")
            continue
        key, rest = raw_line.split(":", 1)
        key = key.strip()
        val = rest.strip()
        if not key:
            errors.append(f"line {line_no}: empty frontmatter key")
            continue
        if not val:
            current_list_key = key
            lists.setdefault(key, [])
            fields[key] = ""
            continue
        fields[key] = val
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            items = [part.strip().strip('"').strip("'") for part in inner.split(",") if part.strip()] if inner else []
            lists[key] = items

    return {"fields": fields, "lists": lists, "end_line": end_idx + 1}, errors


def _is_write_tool(tool_name: str) -> bool:
    norm = tool_name.strip().lower()
    if norm in _WRITE_TOOL_EXACT:
        return True
    return any(part in norm for part in _WRITE_TOOL_PARTS)


def _add_finding(
    findings: list[dict[str, Any]],
    severity: str,
    rule: str,
    file_name: str,
    message: str,
    line: int | None = None,
) -> None:
    entry: dict[str, Any] = {
        "severity": severity,
        "rule": rule,
        "file": file_name,
        "message": message,
    }
    if line is not None:
        entry["line"] = line
    findings.append(entry)


def _scan_text_hygiene(
    text: str,
    file_name: str,
    check_pii: bool,
    findings: list[dict[str, Any]],
) -> None:
    for line_no, line in enumerate(text.splitlines(), start=1):
        for match in _HOME_PATH_RE.finditer(line):
            _add_finding(
                findings,
                "error",
                "hardcoded_home_path",
                file_name,
                f"hardcoded user home path detected ({_redact_home_path(match.group(0))})",
                line_no,
            )
        if not check_pii:
            continue
        for match in _EMAIL_RE.finditer(line):
            domain = match.group(2).lower()
            if domain not in _EXAMPLE_DOMAINS:
                _add_finding(findings, "error", "pii_email", file_name, "non-example email address detected", line_no)
        if _PHONE_RE.search(line):
            _add_finding(findings, "error", "pii_phone", file_name, "phone number pattern detected", line_no)
        if _PRIVATE_IP_RE.search(line):
            _add_finding(findings, "error", "pii_private_ip", file_name, "private IP address detected", line_no)
        if _SECRET_PREFIX_RE.search(line):
            _add_finding(findings, "error", "pii_secret_token", file_name, "secret/token prefix detected", line_no)


def _load_i18n_atoms(
    path: Path,
    layer: str,
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Load the 'atoms' object from a subagents-i18n.json SSOT dictionary."""
    if not path.is_file():
        _add_finding(
            findings,
            "error",
            "i18n_file_invalid",
            path.name,
            f"{layer} i18n dictionary not found: {path}",
        )
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        _add_finding(
            findings,
            "error",
            "i18n_file_invalid",
            path.name,
            f"failed to parse {layer} i18n dictionary ({exc})",
        )
        return {}
    if not isinstance(payload, dict) or not isinstance(payload.get("atoms"), dict):
        _add_finding(
            findings,
            "error",
            "i18n_file_invalid",
            path.name,
            f"{layer} i18n dictionary must be a JSON object with an 'atoms' map",
        )
        return {}
    return payload["atoms"]


def _non_empty_title(entry: Any, locale: str) -> bool:
    if not isinstance(entry, dict):
        return False
    loc = entry.get(locale)
    return isinstance(loc, dict) and isinstance(loc.get("title"), str) and bool(loc["title"].strip())


def _audit_i18n_coverage(
    agents_summary: list[dict[str, Any]],
    public_i18n: Path | None,
    private_i18n: Path | None,
    findings: list[dict[str, Any]],
) -> dict[str, Any]:
    """Verify 100% zh.title & en.title coverage across public + private SSOT dictionaries."""
    public_atoms = _load_i18n_atoms(public_i18n, "public", findings) if public_i18n else {}
    private_atoms = _load_i18n_atoms(private_i18n, "private", findings) if private_i18n else {}
    merged: dict[str, Any] = {**public_atoms, **private_atoms}

    checked = 0
    covered = 0
    missing_agents: list[str] = []

    for agent in agents_summary:
        name = agent.get("name", "")
        file_name = agent.get("file", "<unknown>")
        if not name:
            continue
        checked += 1
        entry = merged.get(name)
        if entry is None:
            missing_agents.append(name)
            _add_finding(
                findings,
                "error",
                "missing_i18n_entry",
                file_name,
                f"agent '{name}' is missing from subagents-i18n.json (public + private SSOT)",
            )
            continue

        missing_locales = [loc for loc in ("zh", "en") if not _non_empty_title(entry, loc)]
        if missing_locales:
            missing_agents.append(name)
            fields_str = ", ".join(f"{loc}.title" for loc in missing_locales)
            _add_finding(
                findings,
                "error",
                "missing_i18n_title",
                file_name,
                f"agent '{name}' is missing required i18n field(s): {fields_str}",
            )
        else:
            covered += 1

    coverage_pct = round((covered / checked) * 100, 2) if checked > 0 else 100.0
    return {
        "enabled": True,
        "public_entries": len(public_atoms),
        "private_entries": len(private_atoms),
        "checked_agents": checked,
        "covered_agents": covered,
        "coverage_pct": coverage_pct,
        "missing_agents": missing_agents,
    }


def audit_fleet(
    agents_dir: Path,
    max_desc_bytes: int,
    max_fleet_bytes: int,
    check_pii: bool,
    public_i18n: Path | None = None,
    private_i18n: Path | None = None,
) -> dict[str, Any]:
    """Audit all top-level agent markdown definitions inside agents_dir."""
    findings: list[dict[str, Any]] = []
    agents_summary: list[dict[str, Any]] = []
    seen_names: dict[str, str] = {}
    fleet_bytes = 0

    md_files = sorted(
        path for path in agents_dir.iterdir()
        if path.is_file() and path.suffix == ".md" and not path.name.startswith(".") and path.name.lower() != "readme.md"
    )

    for path in md_files:
        text = path.read_text(encoding="utf-8", errors="replace")
        _scan_text_hygiene(text, path.name, check_pii=check_pii, findings=findings)

        parsed, fm_errors = parse_frontmatter(text)
        for err in fm_errors:
            _add_finding(findings, "error", "frontmatter_invalid", path.name, err)
        if parsed is None:
            continue

        fields: dict[str, str] = parsed["fields"]
        lists: dict[str, list[str]] = parsed["lists"]

        raw_name = fields.get("name", "").strip()
        if not raw_name:
            _add_finding(findings, "error", "missing_name", path.name, "frontmatter missing required 'name' field")
            name = ""
        else:
            name = _strip_yaml_comment_unquoted(raw_name).strip('"').strip("'")
            if not _is_quoted(raw_name) and _CJK_RE.search(raw_name):
                _add_finding(findings, "error", "unquoted_cjk", path.name, "unquoted CJK characters in 'name' field")
            if name != path.stem:
                _add_finding(
                    findings,
                    "warning",
                    "name_filename_mismatch",
                    path.name,
                    f"frontmatter name '{name}' does not match filename stem '{path.stem}'",
                )
            if not _AGENT_NAME_RE.match(name):
                _add_finding(
                    findings,
                    "error",
                    "invalid_prefix_grammar",
                    path.name,
                    f"agent name '{name}' violates 9-prefix grammar ({'|'.join(VALID_PREFIXES)})-<role>",
                )
            if name in seen_names:
                _add_finding(
                    findings,
                    "error",
                    "duplicate_agent_name",
                    path.name,
                    f"duplicate agent name '{name}' (already defined in {seen_names[name]})",
                )
            else:
                seen_names[name] = path.name

        for key, raw_val in fields.items():
            if not raw_val or raw_val.startswith("["):
                continue
            if not _is_quoted(raw_val) and _CJK_RE.search(raw_val):
                _add_finding(
                    findings,
                    "error",
                    "unquoted_cjk",
                    path.name,
                    f"unquoted CJK characters in frontmatter field '{key}'",
                )

        raw_desc = fields.get("description", "").strip()
        desc_text = ""
        desc_bytes = 0
        if not raw_desc:
            _add_finding(
                findings,
                "error",
                "missing_description",
                path.name,
                "frontmatter missing required 'description' field",
            )
        else:
            is_double_quoted = len(raw_desc) >= 2 and raw_desc.startswith('"') and raw_desc.endswith('"')
            if not is_double_quoted:
                _add_finding(
                    findings,
                    "error",
                    "description_not_double_quoted",
                    path.name,
                    "description must be wrapped in double quotes",
                )
                if ": " in raw_desc:
                    _add_finding(
                        findings,
                        "error",
                        "unquoted_colon_space",
                        path.name,
                        "unquoted ': ' in description risks YAML parse failure",
                    )
                if "#" in raw_desc:
                    _add_finding(
                        findings,
                        "error",
                        "unquoted_hash_truncation",
                        path.name,
                        "unquoted '#' in description risks YAML comment truncation",
                    )
                desc_text = _strip_yaml_comment_unquoted(raw_desc).strip("'")
            else:
                unquoted = _unquote_double(raw_desc)
                desc_text = unquoted if unquoted is not None else raw_desc[1:-1]
                if _CJK_RE.search(desc_text):
                    _add_finding(
                        findings,
                        "warning",
                        "cjk_in_description",
                        path.name,
                        "CJK characters in routing description; prefer concise English",
                    )

            desc_bytes = len(desc_text.encode("utf-8"))
            if desc_bytes > max_desc_bytes:
                _add_finding(
                    findings,
                    "error",
                    "description_too_long",
                    path.name,
                    f"description is {desc_bytes} UTF-8 bytes (limit: {max_desc_bytes})",
                )

        if name and desc_text:
            fleet_bytes += len(f"- {name}: {desc_text}\n".encode("utf-8"))

        tools = lists.get("tools", [])
        if name.startswith(_RO_PREFIXES):
            write_tools = sorted({tool for tool in tools if _is_write_tool(tool)})
            if write_tools:
                _add_finding(
                    findings,
                    "error",
                    "ro_write_tool_drift",
                    path.name,
                    f"read-only/design/qa role '{name}' declares mutating tool(s): {', '.join(write_tools)}",
                )
            if name.startswith("review-") and any(t.strip().lower() in ("bash", "shell", "run_command") for t in tools):
                _add_finding(
                    findings,
                    "warning",
                    "review_shell_tool",
                    path.name,
                    f"review role '{name}' declares shell execution tool; verify strict read-only need",
                )

        agents_summary.append(
            {
                "file": path.name,
                "name": name,
                "description_bytes": desc_bytes,
                "tools": tools,
            }
        )

    if fleet_bytes > max_fleet_bytes:
        _add_finding(
            findings,
            "error",
            "fleet_budget_exceeded",
            "<fleet>",
            f"total fleet routing bytes {fleet_bytes} exceeds limit {max_fleet_bytes}",
        )

    i18n_coverage: dict[str, Any] | None = None
    if public_i18n is not None or private_i18n is not None:
        i18n_coverage = _audit_i18n_coverage(
            agents_summary=agents_summary,
            public_i18n=public_i18n,
            private_i18n=private_i18n,
            findings=findings,
        )

    errors_count = sum(1 for item in findings if item["severity"] == "error")
    warnings_count = sum(1 for item in findings if item["severity"] == "warning")
    utilization_pct = round((fleet_bytes / max_fleet_bytes) * 100, 2) if max_fleet_bytes > 0 else 0.0

    report: dict[str, Any] = {
        "status": "fail" if errors_count > 0 else "pass",
        "agents_dir": str(agents_dir),
        "agent_count": len(md_files),
        "fleet_bytes": fleet_bytes,
        "max_fleet_bytes": max_fleet_bytes,
        "max_desc_bytes": max_desc_bytes,
        "utilization_pct": utilization_pct,
        "errors_count": errors_count,
        "warnings_count": warnings_count,
        "agents": agents_summary,
        "findings": findings,
    }
    if i18n_coverage is not None:
        report["i18n_coverage"] = i18n_coverage
    return report


def _print_human(report: dict[str, Any]) -> None:
    i18n_str = ""
    cov = report.get("i18n_coverage")
    if isinstance(cov, dict) and cov.get("enabled"):
        i18n_str = f" i18n={cov['covered_agents']}/{cov['checked_agents']}({cov['coverage_pct']}%)"
    print(
        f"status={report['status']} agents={report['agent_count']} "
        f"fleet_bytes={report['fleet_bytes']}/{report['max_fleet_bytes']} "
        f"({report['utilization_pct']}%){i18n_str} errors={report['errors_count']} warnings={report['warnings_count']}"
    )
    for finding in report["findings"]:
        loc = f":{finding['line']}" if "line" in finding else ""
        print(f"  [{finding['severity'].upper()}] {finding['file']}{loc} ({finding['rule']}): {finding['message']}")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="audit_agent_fleet.py",
        description="Audit agent markdown definitions for frontmatter, byte budgets, naming, tool drift, PII, and dual-layer i18n coverage.",
    )
    parser.add_argument("--agents-dir", required=True, help="Directory containing agent *.md files.")
    parser.add_argument("--max-desc-bytes", type=int, default=160, help="Max UTF-8 bytes per description (default: 160).")
    parser.add_argument("--max-fleet-bytes", type=int, default=28000, help="Max total fleet bytes (default: 28000).")
    parser.add_argument("--check-pii", action="store_true", help="Enable email/phone/private-IP/token prefix scanning.")
    parser.add_argument("--public-i18n", help="Path to public core/i18n/subagents-i18n.json SSOT dictionary.")
    parser.add_argument("--private-i18n", help="Path to private atoms/subagents-i18n.json SSOT dictionary.")
    parser.add_argument("--json", action="store_true", help="Emit structured JSON report.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    agents_dir = Path(args.agents_dir)
    if not agents_dir.is_dir():
        err = {"status": "error", "error": f"agents directory not found: {args.agents_dir}"}
        if args.json:
            print(json.dumps(err, indent=2))
        else:
            print(err["error"], file=sys.stderr)
        return EXIT_ERROR

    report = audit_fleet(
        agents_dir=agents_dir,
        max_desc_bytes=args.max_desc_bytes,
        max_fleet_bytes=args.max_fleet_bytes,
        check_pii=bool(args.check_pii),
        public_i18n=Path(args.public_i18n) if args.public_i18n else None,
        private_i18n=Path(args.private_i18n) if args.private_i18n else None,
    )
    if args.json:
        print(json.dumps(report, indent=2, ensure_ascii=False))
    else:
        _print_human(report)
    return EXIT_ERROR if report["errors_count"] > 0 else EXIT_OK


if __name__ == "__main__":
    sys.exit(main())
