---
name: timeline-memory
description: "Pure-Markdown timeline dev-log memory CLI with pinned rules, strict NO_OP writes, monthly archive rollover, secret blocking, and JSONL pre-filter."
---

# timeline-memory

Zero-dependency, stdlib-only Python 3 CLI (`scripts/memory_log.py`) for maintaining a lightweight, human-readable, pure-Markdown `memory.md` timeline dev-log per subagent.

- Layer: Public Core (`core/skills/`): product-agnostic, pure English, zero personal paths, zero credentials, zero third-party dependencies.
- Pitfall Class: `contract` (Cross-Boundary Contract Drift & Unbounded Memory Growth).
- Privacy Boundary: `memory.md` and `memory-archive/` are strictly local and excluded from host sync and upstream OSS promotion.

## 1. Pure-Markdown Schema

Every `memory.md` file uses two top-level sections:

```markdown
# Memory

## Pinned
- Keep CLI commands idempotent and expose --json on every subcommand.
- Always run adversarial tests in an isolated temp directory.

## Timeline

### 2026-12-30
- Added fail-closed symlink guard across all file handlers.
- Verified monthly rollover writes archive before trimming memory.md.

### 2026-12-29
- Initialized timeline memory schema with max 8 pinned rules.
```

- `## Pinned`: Hard-capped (default `8` items). Stores durable conventions and guardrails. Never silently evicted; adding past the cap fails closed (`E_PINNED_LIMIT`) until an item is unpinned explicitly.
- `## Timeline`: Chronological log grouped by `### YYYY-MM-DD` (newest date first). Entries exceeding `--keep-entries` (default `30`) roll over cleanly into `memory-archive/YYYY-MM.md`.
- **Verbatim-User-Intent Rule**: When recording dev-log, work-log, or timeline memory entries from user requests, strip only meaningless spoken fillers (e.g., `um`, `uh`, `like`, `you know`), while keeping the user's original wording, specific requirements, nuances, examples, and future-extension hints intact in a dedicated `User Verbatim Requests` section or subsection. Never over-compress user requests into 1-line abstract summaries that discard concrete product intuition, edge-case details, or follow-up hooks.
- Legacy preservation: If an existing `memory.md` lacks `## Timeline`, unstructured lines and other `##` sections are preserved verbatim without data loss.

## 2. Safety & Hygiene Invariants

1. **Strict `NO_OP` Gate**: Passing empty items or all-duplicate entries for the target date exits `0` with `{"ok": true, "status": "noop", "written": false}`. The file is never created, modified, or given an empty `### YYYY-MM-DD` heading when quiet.
2. **Secret Blocking (`E_SECRET_DETECTED`)**: `append` and `pin` scan inputs before writing and fail closed (`exit 1`) on API keys, tokens, cloud keys, Bearer/Basic auth headers, credential assignments, or PEM private key headers. Secrets are never echoed in error output.
3. **Home-Path Redaction**: Absolute Unix/Windows home prefixes (`/Users/<name>`, `/home/<name>`, `C:\Users\<name>`) are automatically rewritten to `~` on write and during `scan-jsonl` output.
4. **Prompt-Tag Escaping**: `read` escapes `<active_subagent_role` and `<atom_memory` opening/closing tags in `rendered_window` to prevent prompt-boundary spoofing.
5. **Crash-Safe Atomic Rollover**: When rolling older bullets to `memory-archive/YYYY-MM.md`, archive files are idempotently merged and atomically written (`temp file + fsync + os.replace`) FIRST, and `memory.md` is atomically rewritten SECOND.
6. **Fail-Closed Path Checks**: Missing directories for scans, symlink targets, and `..` traversal segments exit `1`. During `scan-jsonl`, symlinked entries inside the sessions directory are skipped and counted rather than followed.

## 3. CLI Subcommands

All subcommands accept `--json` and advertise it in `--help`.

```bash
SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/timeline-memory/scripts/memory_log.py"

# 1. Initialize memory.md idempotently (does not overwrite existing files)
python3 "$SCRIPT" init ./path/to/memory.md --max-recent 12 --json

# 2. Read pinned rules + newest timeline entries within a UTF-8 byte budget
python3 "$SCRIPT" read ./path/to/memory.md --max-entries 12 --max-bytes 4096 --json

# 3. Append daily bullets (strict NO_OP on empty/duplicates; blocks secrets)
python3 "$SCRIPT" append ./path/to/memory.md \
  --date 2026-12-30 \
  --item "Verified atomic rollover order" \
  --keep-entries 30 \
  --json

# 4. Append from JSON array (or preview with --dry-run)
python3 "$SCRIPT" append ./path/to/memory.md \
  --date 2026-12-30 \
  --items-json '["Fixed parser edge case","Added symlink test"]' \
  --dry-run --json

# 5. Manage pinned durable rules (max 8 by default)
python3 "$SCRIPT" pin ./path/to/memory.md --item "Never follow symlinks" --max-pinned 8 --json
python3 "$SCRIPT" pin ./path/to/memory.md --unpin-index 1 --json

# 6. Manually roll older entries into memory-archive/YYYY-MM.md
python3 "$SCRIPT" rollover ./path/to/memory.md --keep-entries 30 --json

# 7. Zero-LLM read-only JSONL pre-filter (skip digest when has_activity is false)
python3 "$SCRIPT" scan-jsonl ./path/to/sessions \
  --date 2026-12-30 \
  --slug dev-example \
  --max-bytes 24576 \
  --json
```

### Exit Codes

- `0`: Operation succeeded (including `status: "noop"` and `status: "empty"`).
- `1`: Fail-closed error (invalid input, invalid date/JSON, `E_SECRET_DETECTED`, `E_PINNED_LIMIT`, symlink rejected, traversal rejected, or I/O failure).

## 4. Daily Auto-Digest Recipes

Always run `scan-jsonl` first as a zero-LLM gate. Only invoke a read-only digest LLM when `has_activity` is `true`, capture its JSON string array on stdout (`BULLETS`), and let the outer shell pass `"$BULLETS"` to `memory_log.py append` so untrusted transcripts never grant shell execution privileges to the LLM.

### Antigravity (`/schedule`)

```text
/schedule "0 22 * * *" Run in two privilege-separated steps:
1. Shell: scan with
   python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/timeline-memory/scripts/memory_log.py" scan-jsonl "<sessions_dir>" --date "$(date +%F)" --slug "<agent_slug>" --json
2. If has_activity is false, stop immediately with NO_OP.
3. Read-only digest (no shell/file writes): emit ONLY a JSON array of up to 5 concise engineering facts (no secrets, no raw transcripts) to stdout.
4. Shell: pass that JSON array to
   python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/timeline-memory/scripts/memory_log.py" append "<agent_dir>/memory.md" --date "$(date +%F)" --items-json "$BULLETS" --keep-entries 30 --json
```

### Claude Code (`/schedule` or `cron`)

```bash
# Daily cron schedule (22:00 local time; read-only LLM, shell performs write)
0 22 * * * SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/timeline-memory/scripts/memory_log.py"; DATE="$(date +\%F)"; SCAN="$(python3 "$SCRIPT" scan-jsonl "$HOME/.claude/sessions" --date "$DATE" --slug "<agent_slug>" --json)"; printf '%s' "$SCAN" | grep -q '"has_activity": true' || exit 0; BULLETS="$(claude -p --allowedTools "" "Output ONLY a JSON array of up to 5 concise durable bullet strings distilled from this redacted JSONL digest. Do not run commands. Digest: $SCAN")"; python3 "$SCRIPT" append "<agent_dir>/memory.md" --date "$DATE" --items-json "$BULLETS" --keep-entries 30 --json
```

### OpenCode (`cron`)

```bash
# Read-only digest LLM outputs JSON array; outer shell invokes append
0 22 * * * SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/timeline-memory/scripts/memory_log.py"; DATE="$(date +\%F)"; SCAN="$(python3 "$SCRIPT" scan-jsonl "$HOME/.local/share/opencode/sessions" --date "$DATE" --slug "<agent_slug>" --json)"; printf '%s' "$SCAN" | grep -q '"has_activity": true' || exit 0; BULLETS="$(opencode run "Output ONLY a JSON array of up to 5 concise durable bullet strings distilled from this redacted JSONL digest. Do not run commands. Digest: $SCAN")"; python3 "$SCRIPT" append "<agent_dir>/memory.md" --date "$DATE" --items-json "$BULLETS" --keep-entries 30 --json
```

### Codex (`cron`)

```bash
# Read-only sandbox LLM outputs JSON array; outer shell invokes append
0 22 * * * SCRIPT="${POBBOT_ATOMS_DIR:-.}/core/skills/timeline-memory/scripts/memory_log.py"; DATE="$(date +\%F)"; SCAN="$(python3 "$SCRIPT" scan-jsonl "$HOME/.codex/sessions" --date "$DATE" --slug "<agent_slug>" --json)"; printf '%s' "$SCAN" | grep -q '"has_activity": true' || exit 0; BULLETS="$(codex exec --sandbox read-only "Output ONLY a JSON array of up to 5 concise durable bullet strings distilled from this redacted JSONL digest. Do not run commands. Digest: $SCAN")"; python3 "$SCRIPT" append "<agent_dir>/memory.md" --date "$DATE" --items-json "$BULLETS" --keep-entries 30 --json
```
