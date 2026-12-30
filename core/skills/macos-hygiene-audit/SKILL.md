---
name: macos-hygiene-audit
description: "Read-only macOS workstation snapshot and delta comparator for disk, swap, memory, pmset, and reclaimable developer cache dry-run audits."
---

# macos-hygiene-audit

Deterministic, strictly read-only macOS workstation hygiene auditor and before/after delta comparator. Designed for measure-first workstation optimization without destructive side effects or privilege escalation.

## Core Principles

1. **Measure First, Delta Second**: Capture a baseline JSON snapshot before any manual optimization, then capture a second snapshot afterward and run `diff` to report exact reclaimed disk bytes, swap delta, and cache-by-cache reductions.
2. **Strictly Read-Only / Dry-Run Script**: `scripts/mac_snapshot.py` never deletes files, never mutates system configuration, never runs `sudo`, and never executes any command listed in `cleanup_candidates[].safe_dry_run_command`.
3. **Safe Cache & Simulator Reclaim Boundaries**:
   - **Eligible ephemeral caches** (re-created automatically by tools):
     - `~/Library/Developer/Xcode/DerivedData`
     - `~/Library/Developer/CoreSimulator/Caches`
     - `~/Library/Caches/Homebrew`
     - `~/.cargo/registry/cache`
     - `~/.npm`
     - `~/.cache/uv`
   - **Protected data (never touch)**: user documents, local knowledge vaults, databases, SSH/signing keys, credential stores, browser profiles, and active workspace source trees.
4. **Hard NO-Auto-`sudo` Rule**: Never invoke or automate `sudo` (`sudo pmset`, `sudo mdutil`, `sudo launchctl`). When privileged tuning is warranted, print the exact copy-paste command alongside its rollback command for explicit human execution.
5. **Zero Destructive Blind `rm -rf`**: Never run blind recursive deletion against unverified or symlinked paths. Inspect candidates first using dry-run commands (`brew cleanup --dry-run`, `uv cache prune --dry-run`, `find ... -exec du -sh {} +`) and confirm active builds or simulators are idle before manual removal.
6. **Path & Secret Hygiene**: Cache paths are always emitted in redacted `~/...` form with no raw home directory usernames in JSON output. Text fields from system commands pass through home-path and credential redaction before serialization.

## Usage

```bash
python3 scripts/mac_snapshot.py snapshot --json > /tmp/mac-before.json
python3 scripts/mac_snapshot.py snapshot --home /path/to/fixture-home --json
python3 scripts/mac_snapshot.py diff --before /tmp/mac-before.json --after /tmp/mac-after.json --json
```

## Subcommands & Flags

### `snapshot`

Collects safe, read-only workstation metrics and emits a deterministic JSON snapshot.

- `--home <dir>`: Optional home directory to scan for developer caches (defaults to current user home). Must exist, be a real directory (leaf symlink rejected), and contain no `..` traversal segments.
- `--max-depth <int>`: Maximum subdirectory depth when walking each cache (default: `8`).
- `--max-entries <int>`: Maximum filesystem entries scanned per cache (default: `20000`).
- `--json`: Emit structured JSON output to stdout (advertised in `--help`).

Collected sections:

- `disk`: Total, used, and free bytes on `/` via `shutil.disk_usage`.
- `caches`: Per-cache exact byte tally (skipping symlinks, deduplicating multi-link regular files), file count, symlink skip count, truncation status, and redacted `~/...` path.
- `darwin_telemetry`: On macOS (`darwin`), timeout-bounded (`5s`, `shell=False`) read-only snapshots of `pmset -g`, `sysctl vm.swapusage`, and `memory_pressure -Q`. Gracefully skipped on non-macOS platforms (e.g., Linux CI).
- `cleanup_candidates`: Non-empty caches ranked descending by bytes with non-destructive `safe_dry_run_command` strings (never executed).

### `diff`

Compares two `snapshot` JSON files and emits exact deltas.

- `--before <path>`: Baseline snapshot JSON file (required; symlinks and `..` traversal rejected).
- `--after <path>`: Post-change snapshot JSON file (required; symlinks and `..` traversal rejected).
- `--json`: Emit structured JSON delta report to stdout.

Computed deltas:

- `disk.reclaimed_bytes`: `after.disk.free_bytes - before.disk.free_bytes`
- `disk.used_delta_bytes`: `after.disk.used_bytes - before.disk.used_bytes`
- `swap.freed_bytes`: `before.swap.used_bytes - after.swap.used_bytes` (when available in both snapshots)
- `memory_pressure.free_percentage_delta`: `after - before` (when available in both snapshots)
- `caches[]`: Cache-by-cache `before_bytes`, `after_bytes`, `delta_bytes`, and `reclaimed_bytes`, ranked descending by `reclaimed_bytes`.

## Exit Codes

- `0`: Snapshot or diff completed cleanly.
- `1`: Fail-closed input, symlink, traversal, JSON schema, or I/O error.

## Safety Verification Workflow

1. Run `snapshot --json` to capture baseline metrics (no mutations).
2. Review `cleanup_candidates[]` and run only safe dry-run commands to confirm scope.
3. Have a human approve or run any manual cleanup or `sudo` command with an explicit rollback plan.
4. Re-run `snapshot --json` and compute exact gains with `diff --before ... --after ... --json`.
