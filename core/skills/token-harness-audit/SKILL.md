---
name: token-harness-audit
description: "Deterministic JSONL session token, cache-cliff, subagent-tree, dispatch-trace, harness-waste, and daily cross-host token report CLIs with --json."
---

# token-harness-audit

Zero-dependency Python 3 CLI (`scripts/analyze_session_tokens.py`) for read-only token accounting, cache-curve diagnostics, subagent-tree traversal, dispatch-trace auditing, and harness-waste checks across JSONL logs.

## CLI Invocation

```bash
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/token-harness-audit/scripts/analyze_session_tokens.py" \
  --input <session_or_transcript.jsonl> [--brain-root <dir>] [--mode full|trace] \
  [--max-depth 4] [--top-n 10] [--cache-cliff-drop 0.35] --json
```

## Accounting Invariants

- **Antigravity transcript**: `input_tokens` is uncached; `total_prompt = input_tokens + cache_read_tokens`.
- **Codex / OpenAI rollout**: `input_tokens` includes `cached_input_tokens`; `uncached_input = max(0, input_tokens - cached_input_tokens)`.
- **Claude Code**: `total_prompt = input_tokens + cache_read_input_tokens + cache_creation_input_tokens`.
- **Bridge degradation**: Missing linked transcripts report `measurement_mode: "estimated_only"` without fabricating counts.

## Output Contracts (`--mode full` default vs `--mode trace`)

- **`full`** (backward-compatible): `meta`, `user_intent_timeline[]`, `token_summary` (`main`, `subagents_total`, `grand_total`), `cache_curve` (`main_turns[]`, `cache_cliffs[]`, `consecutive_zero_cache_turns`, `subagent_zero_cache_turns`), `subagent_tree[]`, `model_tier_breakdown`, `waste_diagnostics`, and `trace_audit`.
- **`trace`** (compact high-signal JSON):
  - `meta`: `input_path`, `detected_format`, `measurement_mode`, `total_subagent_invocations`, `unique_type_names`, `session_duration_s`.
  - `dispatch_timeline[]`: chronological spawns with `step_index`, `ts`, `conversation_id`, `type_name`, `role`, `requested_model`, `model_tier`, `turns`, `prompt_tokens`, `status`, and shared `parallel_batch_id`.
  - `parallelism_audit`: `total_batches`, `parallel_batches`, `single_dispatch_batches`, `max_batch_concurrency`, `avg_batch_size`, and `sequential_bursts[]` (`<= 90s` contiguous single-dispatch runs).
  - `split_signals[]`: repeated `type_name` (`>= 2`) with role diversity and `signal_level` (`strong|watch|normal`).
  - `granularity_and_routing_audit`: `tiny_dispatches[]` (`turns <= 2`), `giant_long_lived_subagents[]` (`turns >= 80` or peak `>= 250k`), `duplicate_role_dispatches[]`, and `over_tiered_dispatches[]`.

## Exit Codes

- `0`: Audit completed cleanly.
- `1`: Fail-closed rejection (missing file, directory, symlink, traversal, unreadable input, or invalid flags).

## Daily Cross-Host Report (`scripts/daily_token_report.py`)

Zero-dependency, read-only daily token rollup across `antigravity`, `claude`, `codex`, and `pobbot` JSONL logs with no network/RPC calls, recursive subagent merging, cycle guards, cross-session overlap deduplication, low-cache warnings, and secret/home-path redaction.

```bash
python3 "${POBBOT_ATOMS_DIR:-.}/core/skills/token-harness-audit/scripts/daily_token_report.py" \
  --date YYYY-MM-DD [--source auto|antigravity|claude|codex|pobbot] [--root <dir>] \
  [--tz-offset +08:00] [--format json|markdown] [--json] \
  [--top-models 3] [--low-cache-min-tokens 5000000] [--low-cache-min-hit-rate 0.90]
```

### Daily Report Host Invariants

- **Antigravity**: `uncached_input = input_tokens`, `cache_read = cache_read_tokens`, `cache_write = 0`; `CHECKPOINT` snapshots excluded. Child edges come only from anchored `Created the following subagent` headers on `GENERIC` steps or structured `result`/`tool_result.conversationId` fields (never `sender=` or raw stdout).
- **Claude Code**: `total_prompt = input_tokens + cache_read_input_tokens + cache_creation_input_tokens`; files under `subagents/*.jsonl` or `isSidechain: true` merge into their parent session.
- **Codex / OpenAI**: `input_tokens` includes `cached_input_tokens`; `uncached_input = max(0, input_tokens - cached_input_tokens)`. Prefers `last_token_usage` per date and falls back to the latest `total_token_usage` snapshot only when no `last_token_usage` exists in the file.
- **PobBot**: Parses inline usage records (`usage` dict or `type` in `usage|token_usage|llm_usage|assistant|turn`); OpenAI-style `prompt_tokens`/`cached_tokens` subtract `cache_read` from raw input while Anthropic-style `input_tokens` stay uncached. Bridge-only sessions without inline usage or resolved transcripts trigger `measurement_mode: "estimated_only"` and a warning.
- **Totals & Billable**: `total_tokens = total_prompt + output_tokens`, `active_billable = uncached_input + cache_write + output_tokens`, `cache_hit_rate = clamp(cache_read / total_prompt, 0.0, 1.0)`.
- **Measurement Mode**: `"exact"` when all observed usage comes from exact numeric fields with all linked subagents present; `"estimated_only"` when a linked subagent transcript is missing, a PobBot bridge session has no inline usage, or a numeric token field is malformed.
- **Exit Codes**: `0` on success; `1` on invalid `--date`, `--tz-offset`, `--root` (missing, non-dir, symlink, traversal), or out-of-range numeric flags. Symlinked files/subdirs inside scan roots are skipped with a warning.
