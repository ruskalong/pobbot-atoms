"""Antigravity adapter: frontmatter YAML safety, <subagents> budget, and file size gates."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from ..manifest import DEFAULT_BUDGETS

_FRONTMATTER_KEY_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_-]*):(.*)$")
_HAN_CHAR_RE = re.compile(r"[\u4e00-\u9fff]")
_H1_HEADING_RE = re.compile(r"^\s*#\s+\S")
_INLINE_CODE_RE = re.compile(r"`[^`]*`")
_DOUBLE_QUOTED_RE = re.compile(r'"[^"]*"')
_CJK_QUOTED_RE = re.compile(r"“[^”]*”|「[^」]*」|『[^』]*』")
_CATEGORY_PREFIX_RE = re.compile(r"^[a-z][a-z0-9-]{0,31}$")
_YAML_ESCAPES: dict[str, str] = {
    '"': '"',
    "\\": "\\",
    "/": "/",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "0": "\0",
}


@dataclass(frozen=True)
class AgentMetadata:
    """Parsed Antigravity subagent definition metadata."""

    agent_id: str
    name: str
    description: str
    description_bytes: int
    budget_line_bytes: int
    file_bytes: int
    rel_path: str
    source: str
    tools: tuple[str, ...] = ()
    read_only: bool = True
    prefix: str = ""


@dataclass
class AntigravityBudgetReport:
    """Aggregated Antigravity <subagents> budget report."""

    agents: list[AgentMetadata] = field(default_factory=list)
    total_bytes: int = 0
    max_bytes: int = DEFAULT_BUDGETS["total_subagents_max_bytes"]
    findings: list[dict[str, Any]] = field(default_factory=list)

    @property
    def headroom_bytes(self) -> int:
        return self.max_bytes - self.total_bytes

    def to_dict(self) -> dict[str, Any]:
        return {
            "agent_count": len(self.agents),
            "total_bytes": self.total_bytes,
            "max_bytes": self.max_bytes,
            "headroom_bytes": self.headroom_bytes,
            "agents": [
                {
                    "agent_id": a.agent_id,
                    "name": a.name,
                    "description_bytes": a.description_bytes,
                    "budget_line_bytes": a.budget_line_bytes,
                    "file_bytes": a.file_bytes,
                    "path": a.rel_path,
                    "source": a.source,
                }
                for a in self.agents
            ],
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


def _parse_double_quoted_yaml(raw_val: str) -> tuple[str | None, str | None]:
    """Parse a YAML double-quoted scalar. Returns (parsed_value, error_message)."""
    if not raw_val.startswith('"'):
        return None, "Value is not double-quoted"

    chars: list[str] = []
    i = 1
    n = len(raw_val)
    closed = False
    while i < n:
        ch = raw_val[i]
        if ch == "\\":
            if i + 1 >= n:
                return None, "Unterminated escape sequence in double-quoted string"
            nxt = raw_val[i + 1]
            if nxt in _YAML_ESCAPES:
                chars.append(_YAML_ESCAPES[nxt])
                i += 2
                continue
            return None, f"Unsupported escape sequence '\\{nxt}' in double-quoted string"
        if ch == '"':
            closed = True
            trailing = raw_val[i + 1 :].strip()
            if trailing:
                if trailing.startswith("#"):
                    return None, "Trailing YAML comment after closing quote on description line"
                return None, f"Unexpected trailing content after closing quote: {trailing!r}"
            break
        chars.append(ch)
        i += 1

    if not closed:
        return None, "Unterminated double-quoted string"
    return "".join(chars), None


def _strip_simple_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def parse_agent_frontmatter(
    text: str,
    rel_path: str,
    stem: str,
    budgets: dict[str, int] | None = None,
) -> tuple[AgentMetadata | None, list[dict[str, Any]]]:
    """Validate and parse Antigravity YAML frontmatter for a single agent file."""
    eff_budgets = budgets or DEFAULT_BUDGETS
    warn_bytes = int(eff_budgets.get("description_warn_bytes", 160))
    err_bytes = int(eff_budgets.get("description_error_bytes", 180))
    file_warn_bytes = int(eff_budgets.get("agent_file_warn_bytes", 8192))

    findings: list[dict[str, Any]] = []
    file_bytes = len(text.encode("utf-8"))

    if file_bytes > file_warn_bytes:
        findings.append(
            _make_finding(
                severity="WARN",
                rule="ag-file-size-warn",
                path=rel_path,
                line=1,
                message=(
                    f"Agent file is {file_bytes} bytes (exceeds {file_warn_bytes} B progressive "
                    "disclosure threshold)."
                ),
                fix=(
                    "Slim down the agent prompt and move detailed reference material into a "
                    "dedicated skill or progressive disclosure doc."
                ),
            )
        )

    lines = text.splitlines()
    if not lines or lines[0].strip() != "---":
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-frontmatter-missing",
                path=rel_path,
                line=1,
                message="Agent file is missing YAML frontmatter opening delimiter '---' on line 1.",
                fix="Add YAML frontmatter delimited by '---' with name and double-quoted description.",
            )
        )
        return None, findings

    closing_idx: int | None = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            closing_idx = idx
            break

    if closing_idx is None:
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-frontmatter-unclosed",
                path=rel_path,
                line=1,
                message="YAML frontmatter is missing a closing '---' delimiter.",
                fix="Close the YAML frontmatter block with '---' on its own line.",
            )
        )
        return None, findings

    name = stem
    prefix_override = ""
    desc_raw: str | None = None
    desc_line = 0
    tools_list: list[str] = []
    in_tools_block = False

    for idx in range(1, closing_idx):
        raw_line = lines[idx]
        line_no = idx + 1
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if raw_line[0].isspace():
            if in_tools_block and stripped.startswith("-"):
                item = _strip_simple_quotes(stripped[1:].strip())
                if item:
                    tools_list.append(item)
            continue

        in_tools_block = False
        m = _FRONTMATTER_KEY_RE.match(raw_line)
        if not m:
            continue

        key = m.group(1)
        val_raw = m.group(2).strip()

        if key == "name" and val_raw:
            name = _strip_simple_quotes(val_raw)
        elif key == "prefix" and val_raw:
            cand = _strip_simple_quotes(val_raw).lower()
            if _CATEGORY_PREFIX_RE.match(cand):
                prefix_override = cand
            else:
                findings.append(
                    _make_finding(
                        severity="ERROR",
                        rule="ag-prefix-invalid",
                        path=rel_path,
                        line=line_no,
                        message=f"Invalid frontmatter 'prefix:' value '{cand}'.",
                        fix="Use a lowercase kebab-case category prefix matching ^[a-z][a-z0-9-]{0,31}$.",
                    )
                )
        elif key == "description":
            desc_raw = val_raw
            desc_line = line_no
        elif key == "tools":
            if val_raw.startswith("[") and val_raw.endswith("]"):
                inner = val_raw[1:-1].strip()
                if inner:
                    for part in inner.split(","):
                        t = _strip_simple_quotes(part.strip())
                        if t:
                            tools_list.append(t)
            elif not val_raw:
                in_tools_block = True
        else:
            # Check other unquoted scalar values for YAML '# ' truncation or ': ' corruption
            if val_raw and not (
                val_raw.startswith('"')
                or val_raw.startswith("'")
                or val_raw.startswith("[")
                or val_raw.startswith("{")
                or val_raw in ("|", ">", "|-", ">-")
            ):
                if ": " in val_raw:
                    findings.append(
                        _make_finding(
                            severity="ERROR",
                            rule="ag-yaml-unquoted-colon",
                            path=rel_path,
                            line=line_no,
                            message=(
                                f"Unquoted YAML scalar for '{key}' contains ': ' which causes "
                                "YAML mapping corruption."
                            ),
                            fix=f'Wrap the value of "{key}" in double quotes.',
                        )
                    )

    if desc_raw is None or desc_raw == "":
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-description-missing",
                path=rel_path,
                line=desc_line or 2,
                message="Agent frontmatter is missing a non-empty 'description:' field.",
                fix='Add a concise double-quoted description: "Concise routing summary."',
            )
        )
        return None, findings

    # Validate description quoting and YAML traps
    parsed_desc: str | None = None
    if not desc_raw.startswith('"'):
        # Check for specific YAML hazards first so diagnostics are precise
        if desc_raw.startswith("#") or " #" in desc_raw or "\t#" in desc_raw:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="ag-yaml-hash-truncation",
                    path=rel_path,
                    line=desc_line,
                    message=(
                        "Unquoted 'description:' contains '#' which YAML parses as a comment, "
                        "truncating the routing description."
                    ),
                    fix='Wrap the entire description value in double quotes: description: "...".',
                )
            )
        if ": " in desc_raw:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="ag-yaml-unquoted-colon",
                    path=rel_path,
                    line=desc_line,
                    message=(
                        "Unquoted 'description:' contains ': ' which corrupts YAML frontmatter parsing."
                    ),
                    fix='Wrap the entire description value in double quotes: description: "...".',
                )
            )
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-description-double-quoted",
                path=rel_path,
                line=desc_line,
                message="Antigravity 'description:' must be a single-line double-quoted string.",
                fix='Change description to double-quoted format: description: "Short English routing sentence."',
            )
        )
        # Fallback parsed string for downstream budget estimation
        parsed_desc = _strip_simple_quotes(desc_raw)
    else:
        parsed_desc, quote_err = _parse_double_quoted_yaml(desc_raw)
        if quote_err is not None or parsed_desc is None:
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="ag-description-invalid-quote",
                    path=rel_path,
                    line=desc_line,
                    message=f"Invalid double-quoted 'description:' YAML string: {quote_err}.",
                    fix='Ensure description is a valid single-line double-quoted string with escaped \\" if needed.',
                )
            )
            return None, findings

    if "\n" in parsed_desc or "\r" in parsed_desc:
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-description-multiline",
                path=rel_path,
                line=desc_line,
                message="Agent 'description:' must not contain embedded newlines.",
                fix="Flatten description into a single line under 160 UTF-8 bytes.",
            )
        )

    desc_bytes = len(parsed_desc.encode("utf-8"))
    if desc_bytes > err_bytes:
        findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-description-too-long",
                path=rel_path,
                line=desc_line,
                message=(
                    f"Parsed 'description:' is {desc_bytes} UTF-8 bytes (hard limit: {err_bytes} B)."
                ),
                fix=f"Shorten description to <= {warn_bytes} UTF-8 bytes to prevent <subagents> eviction.",
            )
        )
    elif desc_bytes > warn_bytes:
        findings.append(
            _make_finding(
                severity="WARN",
                rule="ag-description-warn-length",
                path=rel_path,
                line=desc_line,
                message=(
                    f"Parsed 'description:' is {desc_bytes} UTF-8 bytes "
                    f"(recommended target <= {warn_bytes} B, hard limit {err_bytes} B)."
                ),
                fix=f"Tighten description wording to <= {warn_bytes} UTF-8 bytes.",
            )
        )

    budget_line = f"- {name}: {parsed_desc}\n"
    budget_line_bytes = len(budget_line.encode("utf-8"))

    tools_tuple = tuple(tools_list)
    write_tools = {"write_file", "edit_file"}
    read_only = not any(t in write_tools for t in tools_tuple)

    meta = AgentMetadata(
        agent_id=stem,
        name=name,
        description=parsed_desc,
        description_bytes=desc_bytes,
        budget_line_bytes=budget_line_bytes,
        file_bytes=file_bytes,
        rel_path=rel_path,
        source="",
        tools=tools_tuple,
        read_only=read_only,
        prefix=prefix_override,
    )
    return meta, findings


def check_agent_english_body(text: str, rel_path: str) -> list[dict[str, Any]]:
    """Enforce English-only instruction body (ignoring frontmatter, first H1, code, and quoted literals)."""
    lines = text.splitlines()
    idx = 0
    if lines and lines[0].strip() == "---":
        idx = 1
        while idx < len(lines) and lines[idx].strip() != "---":
            idx += 1
        idx += 1

    in_fence = False
    seen_h1 = False
    findings: list[dict[str, Any]] = []

    for line_no in range(idx, len(lines)):
        line = lines[line_no]
        stripped = line.strip()
        if stripped.startswith("```") or stripped.startswith("~~~"):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not seen_h1 and _H1_HEADING_RE.match(line):
            seen_h1 = True
            continue

        cleaned = _INLINE_CODE_RE.sub("", line)
        cleaned = _DOUBLE_QUOTED_RE.sub("", cleaned)
        cleaned = _CJK_QUOTED_RE.sub("", cleaned)
        if _HAN_CHAR_RE.search(cleaned):
            findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="ag-body-non-english",
                    path=rel_path,
                    line=line_no + 1,
                    message="Agent body contains untranslated Chinese text outside code/quotes.",
                    fix="Translate agent body instructions into crisp English; keep localized examples inside quotes or backticks.",
                )
            )
    return findings


def check_antigravity_agents(
    agent_files: list[tuple[str, Path, str]],
    budgets: dict[str, int] | None = None,
) -> AntigravityBudgetReport:
    """Check all managed agent markdown files and compute total <subagents> byte budget.

    agent_files: list of (rel_path, absolute_path, source_label) in merge order
    (core first, then overlay so overlay overrides core on identical agent_id).
    """
    eff_budgets = budgets or DEFAULT_BUDGETS
    max_total = int(eff_budgets.get("total_subagents_max_bytes", 28000))

    report = AntigravityBudgetReport(max_bytes=max_total)
    merged_by_id: dict[str, AgentMetadata] = {}

    for rel_path, abs_path, source_label in agent_files:
        try:
            text = abs_path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            report.findings.append(
                _make_finding(
                    severity="ERROR",
                    rule="ag-agent-not-utf8",
                    path=rel_path,
                    line=1,
                    message="Agent file is not valid UTF-8 text.",
                    fix="Re-save the agent definition file as UTF-8.",
                )
            )
            continue

        meta, file_findings = parse_agent_frontmatter(
            text=text,
            rel_path=rel_path,
            stem=abs_path.stem,
            budgets=eff_budgets,
        )
        report.findings.extend(file_findings)
        report.findings.extend(check_agent_english_body(text=text, rel_path=rel_path))
        if meta is not None:
            merged_meta = AgentMetadata(
                agent_id=meta.agent_id,
                name=meta.name,
                description=meta.description,
                description_bytes=meta.description_bytes,
                budget_line_bytes=meta.budget_line_bytes,
                file_bytes=meta.file_bytes,
                rel_path=meta.rel_path,
                source=source_label,
                tools=meta.tools,
                read_only=meta.read_only,
                prefix=meta.prefix,
            )
            merged_by_id[meta.name] = merged_meta

    report.agents = sorted(merged_by_id.values(), key=lambda a: a.name)
    report.total_bytes = sum(a.budget_line_bytes for a in report.agents)

    if report.total_bytes > report.max_bytes:
        overage = report.total_bytes - report.max_bytes
        report.findings.append(
            _make_finding(
                severity="ERROR",
                rule="ag-budget-exceeded",
                path="atoms.manifest.json",
                line=1,
                message=(
                    f"Total Antigravity <subagents> budget is {report.total_bytes} UTF-8 bytes "
                    f"across {len(report.agents)} agents, exceeding {report.max_bytes} B by {overage} B."
                ),
                fix=(
                    "Shorten agent descriptions or archive/merge redundant subagents until total "
                    f"'- <name>: <desc>\\n' bytes <= {report.max_bytes} B."
                ),
            )
        )

    return report
