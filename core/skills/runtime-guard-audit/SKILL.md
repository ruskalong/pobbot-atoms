---
name: runtime-guard-audit
description: "Deterministic static scan, process/swap snapshot, and diff CLI for runtime reliability and process-storm audits with --json output."
---

# runtime-guard-audit

Zero-dependency Python 3 CLI (`scripts/audit_runtime_guard.py`) for static anti-pattern scanning, sanitized live process/swap snapshotting, and threshold-based snapshot diffing.

## CLI Invocation

```bash
# 1. Static anti-pattern scan (Rust / TS-JS / Python / Go)
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/runtime-guard-audit/scripts/audit_runtime_guard.py" \
  scan --root <repo> [--diff <git-ref>] [--fail-on-p0] --json

# 2. Sanitized live process/swap snapshot (OS fallback, or optional loopback telemetry API)
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/runtime-guard-audit/scripts/audit_runtime_guard.py" \
  snapshot --out <snap.json> [--telemetry-url http://127.0.0.1:<port>] [--watch-pattern <regex>] --json

# 3. Threshold diff between two snapshots
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/runtime-guard-audit/scripts/audit_runtime_guard.py" \
  diff --before <a.json> --after <b.json> \
  [--max-proc-delta 5] [--max-orphan-delta 0] [--max-rss-mb-delta 200] [--max-swap-mb-delta 512] \
  [--fail-on-p0] --json
```

## Static Rules

- `UNGUARDED_SPAWN_TIMEOUT` (`P0`): Timeout wrapper around subprocess spawn lacking cleanup/reap/cancel.
- `MISSING_PROCESS_GROUP_ISOLATION` (`P0`): Daemon/worker/MCP spawn missing process-group isolation.
- `UNBOUNDED_RETRY_OR_BYPASS` (`P0`/`P1`): Unbounded retry loop or zero-cooldown bypass flag.
- `UNBOUNDED_BUFFER_OR_CHANNEL` (`P1`): Unbounded channel/queue or unchecked collection growth in loop.
- `FD_OR_HANDLE_LEAK_RISK` (`P1`): Handle open or subprocess spawn inside loop without cleanup or cap.

## Exit Codes

- `0`: Audit passed (or `CONDITIONAL_PASS` / `BLOCK` without `--fail-on-p0`).
- `1`: Fail-closed rejection (missing file, symlink, traversal, invalid URL/regex/JSON, or I/O error).
- `2`: Policy `BLOCK` triggered with `--fail-on-p0`.
