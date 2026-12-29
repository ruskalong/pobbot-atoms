---
name: jsonl-session-forensics
description: "Deterministic schema-agnostic JSONL session forensics CLI (summary, timeline, anomalies, correlate) with secret redaction & fail-closed validation."
---

# jsonl-session-forensics

Deterministic, zero-dependency Python 3 CLI (`scripts/inspect_jsonl_session.py`) for read-only forensics on AI agent/chat JSONL transcripts and session logs across runtimes (desktop agents, CLI agents, mobile assistants, cloud workers, and custom harnesses).

- Layer: Public Core (`core/skills/`): product-agnostic, pure English, zero personal paths or private terms.
- Pitfall Class: `e2e` (Silent Error Swallowing & Unwired Assets / Stuck Sessions).
- Bound Agent: `data-debug` (Strictly Read-Only).

## 1. Key Capabilities

- **Schema-Agnostic Normalization**: Reads heterogeneous JSONL schemas without repo lock-in, normalizing event role/type (`type`, `role`, `kind`, `event`, nested `message.role` / `payload`), timestamps (`ts_ms`, `timestamp`, `created_at`, `time`, ISO-8601 / epoch s / epoch ms / us / ns), sequence numbers (`seq`, `sequence`, `seq_no`), text/previews (`text`, `content`, `message`, content-block arrays), errors (`error`, `err`, `exception`), and tool-call correlation IDs (`call_id`, `tool_call_id`, `tool_use_id`, content-block `id`).
- **Automatic Secret Redaction**: Masks API keys, Bearer/Basic headers, cloud tokens, PEM private key headers, and credential key-value assignments before emitting any preview or correlated daemon log line.
- **Streaming & Fail-Closed**: Streams files line-by-line (safe on large logs, flags lines `> 64 KB`), handles invalid UTF-8 cleanly, and rejects missing files, directories, symlinks, and invalid numeric flags with structured JSON error output and exit code `1`.

## 2. Four AI-Native Subcommands

All subcommands support `--json` and exit `0` on success or `1` on invalid input / fail-closed rejection:

1. **`summary <jsonl_path> [--json]`**:
   - Line counts (`total_lines`, `non_empty_lines`, `blank_lines`, `parsed_records`), `malformed_lines` (with line numbers and `truncated_tail` flag), `start_ts` / `end_ts` / `duration_s`, `role_counts`, `type_counts`, `seq_range` (`min`, `max`, `count`, `seq_gap_count`, `seq_regression_count`), `last_user`, `last_assistant`, `unanswered_tail` boolean, `error_count`, `unmatched_tool_calls_count`, and `oversized_lines` (`> 65536` bytes).
2. **`timeline <jsonl_path> [--tail N] [--types a,b] [--max-chars 200] [--json]`**:
   - Chronological compact event stream showing `line`, `seq`, ISO-8601 UTC `ts`, `delta_s` from prior timestamped record, normalized `role`/`type`, optional `call_id`, `is_error`, and redacted single-line `preview`.
3. **`anomalies <jsonl_path> [--stale-sec 60] [--json]`**:
   - Automated detector flagging:
     - `unanswered_user_tail`: final user message has no subsequent assistant reply.
     - `truncated_tail` / `malformed_json_line`: incomplete trailing JSON vs mid-stream parse errors.
     - `seq_gap` / `seq_regression`: skipped or non-monotonic sequence numbers.
     - `latency_stall`: `delta_s > stale_sec` between a user prompt and the next assistant reply.
     - `error_record`: crash or error entries with line number and redacted preview.
     - `unmatched_tool_call`: tool call/use IDs without a matching subsequent tool result.
4. **`correlate <jsonl_path> --log <daemon_log_path> [--window-sec 120] [--max-lines 80] [--json]`**:
   - Anchors on the session's unanswered last user message (or latest error / end timestamp) and extracts timestamp-correlated lines within `[anchor - window_sec, anchor + window_sec]` from a daemon/server log (supports ISO-8601, `YYYY-MM-DD HH:MM:SS`, syslog, Android logcat, and JSON log lines). Falls back to redacted log tail (`mode: "tail_fallback"`) when timestamps are absent or unmatched.

## 3. CLI Usage

```bash
# 1. Quick session health & tail-completeness summary
python3 scripts/inspect_jsonl_session.py summary /path/to/session.jsonl --json

# 2. Compact redacted timeline of the last 40 user/assistant/error events
python3 scripts/inspect_jsonl_session.py timeline /path/to/session.jsonl \
  --tail 40 --types user,assistant,error --max-chars 200 --json

# 3. Automated anomaly scan (flag stalls > 30s)
python3 scripts/inspect_jsonl_session.py anomalies /path/to/session.jsonl \
  --stale-sec 30 --json

# 4. Correlate stuck/failing session window with daemon/server logs
python3 scripts/inspect_jsonl_session.py correlate /path/to/session.jsonl \
  --log /path/to/daemon.log --window-sec 120 --max-lines 80 --json
```

## 4. Exit Codes

- `0`: Inspection completed cleanly (anomalies are reported inside JSON payload without failing read-only inspection).
- `1`: Missing file, directory target, symlink target, unreadable file, or invalid CLI arguments (fail-closed, structured JSON error when `--json` is set).
