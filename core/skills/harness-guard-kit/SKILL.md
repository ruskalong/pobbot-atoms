---
name: harness-guard-kit
description: "Fail-open lifecycle hooks for short-lived subagent limits and debounced context watermark reminders with portable JSON config templates."
---

# harness-guard-kit

Zero-dependency Python 3 hook scripts enforcing short-lived subagent hygiene and debounced context compaction reminders. Both scripts fail open (exit `0` with safe allow/`{}` JSON).

## CLI Usage

```bash
# Default stdin hook mode or file-backed --json check
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/harness-guard-kit/scripts/subagent_guard.py" --input payload.json --json
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/harness-guard-kit/scripts/context_watermark.py" --input payload.json --json
```

## Scripts & Environment Overrides

- `scripts/subagent_guard.py` (`PreToolUse` on `send_message`): denies spawned non-`browser` subagents over limit unless `Message` includes `[FORCE_REUSE]`.
  - `AGY_SUBAGENT_MAX_TURNS` / `HARNESS_GUARD_MAX_TURNS` (default `35`)
  - `AGY_SUBAGENT_MAX_PROMPT` / `HARNESS_GUARD_MAX_PROMPT` (default `180000`)
- `scripts/context_watermark.py` (`PreInvocation`): zero-IO fast-path when `invocationNum != 0`; emits debounced `injectSteps` notice and auto-resets below compaction threshold.
  - `AGY_WATERMARK_WARN` / `HARNESS_WATERMARK_WARN` (default `220000`)
  - `AGY_WATERMARK_HIGH` / `HARNESS_WATERMARK_HIGH` (default `350000`)
  - `AGY_WATERMARK_RESET` / `HARNESS_WATERMARK_RESET` (default `120000`, capped at warn)

## Hook Templates

- `templates/antigravity-hooks.json`: native Antigravity `PreToolUse` + `PreInvocation` wiring using `${HARNESS_GUARD_DIR}`.
- `templates/claude-code-hooks.json`: portable Claude Code starter (`PreToolUse` + `UserPromptSubmit`). Adapt host payload fields before enabling in non-Antigravity runtimes.

## Security & Exit Behavior

- Validates paths with `os.lstat` (rejects symlinks, directories, and `..` traversal) and writes state atomically via `tempfile.mkstemp` + `os.replace`.
- Exit code is always `0` in hook/evaluation mode (`{"decision": "allow"}` or `{}` on error/malformed input).
