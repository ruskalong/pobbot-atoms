---
name: agent-fleet-audit
description: "Audit agent markdown fleets for YAML frontmatter integrity, byte budgets, 9-prefix naming, read-only tool drift, and PII or home-path leaks."
---

# agent-fleet-audit

Deterministic read-only auditor for multi-agent markdown fleets (`*.md` with YAML frontmatter).

## Usage

```bash
python3 scripts/audit_agent_fleet.py --agents-dir ./core/agents --json
python3 scripts/audit_agent_fleet.py --agents-dir ./core/agents --max-desc-bytes 160 --max-fleet-bytes 28000 --check-pii --json
```

## Flags

- `--agents-dir <dir>`: Directory containing agent `*.md` definition files (required).
- `--max-desc-bytes <int>`: Maximum UTF-8 bytes per `description` (default: `160`).
- `--max-fleet-bytes <int>`: Maximum total UTF-8 bytes for `- <name>: <description>\n` lines (default: `28000`).
- `--check-pii`: Enable additional email, phone, private IP, and token prefix scanning.
- `--public-i18n <path>`: Optional public `subagents-i18n.json` SSOT dictionary (Core + Packs).
- `--private-i18n <path>`: Optional private `subagents-i18n.json` SSOT dictionary (Project Overlays).
- `--json`: Emit structured JSON report to stdout.

## Checks

- Valid YAML frontmatter containing `name` and double-quoted `description`.
- No unquoted `: `, `#` comment truncation, or unquoted CJK characters in frontmatter.
- Strict 9-prefix naming grammar (`dev|qa|review|design|data|find|note|ops|team`).
- Read-only/write tool drift detection on `review-*`, `qa-*`, and `design-*`.
- Hardcoded user home-path detection (username redacted in output).
- 100% dual-layer `subagents-i18n.json` (`zh.title` & `en.title`) coverage check when `--public-i18n`/`--private-i18n` is passed.
- Exits `0` when error-free, `1` if any error is found.
