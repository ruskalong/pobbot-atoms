---
name: cf-d1-safe
description: "Preflight, classify, snapshot, and safely execute Cloudflare D1 SQL queries with destructive guards and JSON row-delta receipts."
---

# cf-d1-safe

Deterministic wrapper around `wrangler d1 execute` with fail-closed destructive SQL guards, optional pre-mutation table snapshots, and redacted JSON receipts.

## Usage

```bash
python3 scripts/cf_d1_safe_exec.py --db app-db --sql "SELECT COUNT(*) FROM items" --local --json
python3 scripts/cf_d1_safe_exec.py --db app-db --sql-file migration.sql --remote --snapshot-table items --json
python3 scripts/cf_d1_safe_exec.py --db app-db --sql "DROP TABLE old_items" --local --dry-run --json
```

## Flags

- `--db <name>`: D1 database name (required).
- `--sql <query>` | `--sql-file <path>`: SQL input (mutually exclusive).
- `--local` | `--remote`: Execution target (defaults to `--local`).
- `--snapshot-table <table>`: Snapshot target table to scratch JSON before mutating and compute row delta.
- `--snapshot-dir <dir>`: Optional directory for snapshot JSON output.
- `--allow-destructive`: Explicit override required for `DROP`, `TRUNCATE`, or unscoped `DELETE`.
- `--dry-run`: Classify and validate without mutating D1.
- `--wrangler-bin <path>`: Optional override path for the `wrangler` executable.
- `--json`: Emit structured JSON receipt to stdout.

## Guardrails

- Uses `subprocess.run(..., shell=False)` with parameterized argument arrays.
- Classifies SQL into `read-only`, `write`, or `destructive` after stripping comments and literals.
- Blocks `DROP`, `TRUNCATE`, and unscoped `DELETE` (exit code `2`) unless `--allow-destructive` is provided.
- Never echoes API tokens, account IDs, emails, or raw `whoami` output.
