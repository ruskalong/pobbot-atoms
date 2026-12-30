#!/usr/bin/env python3
"""Self-contained unit tests for analyze_session_tokens.py."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "analyze_session_tokens.py"


def _write_jsonl(path: Path, records: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _write_transcript(brain_root: Path, conv_id: str, records: list[dict]) -> Path:
    path = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(path, records)
    return path


def _fake_api_key() -> str:
    return "".join(["s", "k", "-", "test", "ABCD1234EFGH5678IJKL9012"])


def _fake_bearer() -> str:
    return " ".join(["Bearer", "eyJhbGciOi" + "JtestTokenValue123456789"])


def _fake_home_path(suffix: str) -> str:
    return "/" + "Users" + "/" + "alice" + "/" + suffix


class TestAnalyzeSessionTokens(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_help_advertises_json(self) -> None:
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--json", proc.stdout)
        self.assertIn("--input", proc.stdout)
        self.assertIn("--brain-root", proc.stdout)
        self.assertIn("--max-depth", proc.stdout)
        self.assertIn("--top-n", proc.stdout)
        self.assertIn("--cache-cliff-drop", proc.stdout)

    def test_antigravity_accounting_conservation_and_cache_cliff(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            transcript = root / "transcript.jsonl"
            _write_jsonl(
                transcript,
                [
                    {
                        "step_index": 1,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:00+08:00",
                        "content": "Inspect architecture and plan steps",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:05+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 9000,
                        "output_tokens": 200,
                        "content": "Reading files",
                    },
                    {
                        "step_index": 3,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:15:05+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 8000,
                        "cache_read_tokens": 2000,
                        "output_tokens": 300,
                        "content": "After idle gap cache dropped",
                    },
                ],
            )
            proc = self._run("--input", str(transcript), "--cache-cliff-drop", "0.35", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)

            self.assertEqual(data["meta"]["detected_format"], "antigravity_transcript")
            self.assertEqual(data["meta"]["measurement_mode"], "exact")
            main = data["token_summary"]["main"]
            self.assertEqual(main["uncached_input"], 9000)
            self.assertEqual(main["cached_input"], 11000)
            self.assertEqual(main["total_prompt"], main["uncached_input"] + main["cached_input"])
            self.assertLessEqual(main["overall_cache_hit_rate"], 1.0)
            self.assertAlmostEqual(main["overall_cache_hit_rate"], 11000 / 20000, places=4)
            self.assertAlmostEqual(main["effective_uncached_ratio"], 9000 / 20000, places=4)

            cliffs = data["cache_curve"]["cache_cliffs"]
            self.assertEqual(len(cliffs), 1)
            self.assertEqual(cliffs[0]["step_index"], 3)
            self.assertAlmostEqual(cliffs[0]["prev_hit_rate"], 0.9, places=4)
            self.assertAlmostEqual(cliffs[0]["hit_rate"], 0.2, places=4)
            self.assertGreater(cliffs[0]["gap_seconds"], 600)

    def test_pobbot_bridge_two_level_tree_cycle_guard_and_double_encoded_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            main_id = "11111111-1111-1111-1111-111111111111"
            child_id = "22222222-2222-2222-2222-222222222222"
            grand_id = "33333333-3333-3333-3333-333333333333"

            session_path = root / "session.jsonl"
            _write_jsonl(
                session_path,
                [
                    {
                        "type": "meta",
                        "session_id": "sess-001",
                        "acp_session_id": main_id,
                        "created_at_ms": 1798600000000,
                        "updated_at_ms": 1798600600000,
                    },
                    {
                        "type": "binding",
                        "acp_session_id": main_id,
                        "last_synced_seq": 50,
                        "ts_ms": 1798600100000,
                    },
                    {
                        "type": "binding",
                        "acp_session_id": main_id,
                        "last_synced_seq": 20,
                        "ts_ms": 1798600200000,
                    },
                    {
                        "type": "user",
                        "seq": 1,
                        "ts_ms": 1798600001000,
                        "text": "First intent with 中文",
                    },
                    {
                        "type": "error",
                        "seq": 2,
                        "ts_ms": 1798600150000,
                        "exit_code": 1,
                        "message": f"Boom with {_fake_api_key()}",
                    },
                    {
                        "type": "user",
                        "seq": 3,
                        "ts_ms": 1798600300000,
                        "text": "Second intent",
                    },
                ],
            )

            # Main spawns child (double-JSON-encoded args!) and has a CANCELED turn
            _write_transcript(
                brain,
                main_id,
                [
                    {
                        "step_index": 1,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:01+08:00",
                        "content": "First intent with 中文",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:03+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 500,
                        "cache_read_tokens": 1500,
                        "output_tokens": 100,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("dev-backend"),
                                    "Role": json.dumps("Backend Builder"),
                                    "Model": json.dumps("Gemini Helium (High)"),
                                    "Prompt": json.dumps("Build feature"),
                                },
                            }
                        ],
                    },
                    {
                        "step_index": 3,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:04+08:00",
                        "content": (
                            "Created At: 2026-12-30T10:00:04+08:00\n"
                            "Completed At: 2026-12-30T10:00:06+08:00\n"
                            "Created the following subagent:\n"
                            f'{{\n  "conversationId": "{child_id}",\n'
                            f'  "logAbsoluteUri": "file://{brain}/{child_id}/.system_generated/logs/transcript.jsonl"\n}}'
                        ),
                    },
                    {
                        "step_index": 4,
                        "type": "PLANNER_RESPONSE",
                        "status": "CANCELED",
                        "created_at": "2026-12-30T10:00:10+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 400,
                        "cache_read_tokens": 600,
                        "output_tokens": 50,
                        "content": "canceled",
                    },
                    {
                        "step_index": 5,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:05:00+08:00",
                        "content": "Second intent",
                    },
                    {
                        "step_index": 6,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:05:05+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 300,
                        "cache_read_tokens": 2700,
                        "output_tokens": 80,
                        "tool_calls": [
                            {
                                "name": "send_message",
                                "args": {
                                    "Recipient": json.dumps(child_id),
                                    "Message": json.dumps("Continue"),
                                },
                            }
                        ],
                    },
                ],
            )

            # Child spawns grandchild and references main (cycle!)
            _write_transcript(
                brain,
                child_id,
                [
                    {
                        "step_index": 1,
                        "type": "SYSTEM_MESSAGE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:07+08:00",
                        "content": f"[Message] sender={main_id} content=Build",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:08+08:00",
                        "model": "gemini-helium-high",
                        "input_tokens": 200,
                        "cache_read_tokens": 800,
                        "output_tokens": 60,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps(json.dumps("qa-unit")),
                                    "Role": json.dumps(json.dumps("Unit Verifier")),
                                    "Model": json.dumps(json.dumps("Gemini Hydrogen (Medium)")),
                                    "Prompt": json.dumps("Run tests"),
                                },
                            }
                        ],
                    },
                    {
                        "step_index": 3,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:09+08:00",
                        "content": (
                            "Created At: 2026-12-30T10:00:09+08:00\n"
                            "Completed At: 2026-12-30T10:00:10+08:00\n"
                            f'{{"conversationId": "{grand_id}"}}'
                        ),
                    },
                ],
            )

            # Grandchild sends back to child (cycle!) and main (cycle!)
            _write_transcript(
                brain,
                grand_id,
                [
                    {
                        "step_index": 1,
                        "type": "SYSTEM_MESSAGE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:11+08:00",
                        "content": f"[Message] sender={child_id} content=Verify",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:12+08:00",
                        "model": "gemini-4-hydrogen-medium",
                        "input_tokens": 100,
                        "cache_read_tokens": 400,
                        "output_tokens": 40,
                        "tool_calls": [
                            {
                                "name": "send_message",
                                "args": {"Recipient": json.dumps(main_id), "Message": json.dumps("Done")},
                            }
                        ],
                    },
                ],
            )

            proc = self._run("--input", str(session_path), "--brain-root", str(brain), "--max-depth", "4", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)

            self.assertEqual(data["meta"]["detected_format"], "pobbot_session")
            self.assertEqual(data["meta"]["measurement_mode"], "exact")
            self.assertEqual(data["meta"]["total_subagents"], 2)

            tree = {n["conversation_id"]: n for n in data["subagent_tree"]}
            self.assertIn(child_id, tree)
            self.assertIn(grand_id, tree)
            self.assertEqual(tree[child_id]["depth"], 1)
            self.assertEqual(tree[child_id]["type_name"], "dev-backend")
            self.assertEqual(tree[child_id]["requested_model"], "Gemini Helium (High)")
            self.assertEqual(tree[child_id]["model_tier"], "helium")
            self.assertEqual(tree[grand_id]["depth"], 2)
            self.assertEqual(tree[grand_id]["type_name"], "qa-unit")
            self.assertEqual(tree[grand_id]["role"], "Unit Verifier")
            self.assertEqual(tree[grand_id]["requested_model"], "Gemini Hydrogen (Medium)")
            self.assertEqual(tree[grand_id]["model_tier"], "hydrogen")

            # Grand total conservation: main + subagents == grand_total
            gt = data["token_summary"]["grand_total"]
            main = data["token_summary"]["main"]
            sub = data["token_summary"]["subagents_total"]
            self.assertEqual(gt["uncached_input"], main["uncached_input"] + sub["uncached_input"])
            self.assertEqual(gt["cached_input"], main["cached_input"] + sub["cached_input"])
            self.assertEqual(gt["total_prompt"], gt["uncached_input"] + gt["cached_input"])

            # Canceled turn sunk tokens
            canc = data["waste_diagnostics"]["canceled_turns"]
            self.assertEqual(canc["main"]["count"], 1)
            self.assertEqual(canc["main"]["sunk_uncached_input"], 400)
            self.assertEqual(canc["main"]["sunk_cached_input"], 600)
            self.assertEqual(canc["main"]["sunk_output"], 50)

            # Binding seq regression and redacted error message
            rebinds = data["waste_diagnostics"]["acp_rebinds_and_errors"]
            self.assertEqual(rebinds["error_count"], 1)
            self.assertEqual(len(rebinds["seq_regressions"]), 1)
            self.assertNotIn(_fake_api_key(), proc.stdout)

            # User intent timeline sliced into 2 segments
            intents = data["user_intent_timeline"]
            self.assertEqual(len(intents), 2)
            self.assertEqual(intents[0]["subagents_spawned"], 1)
            self.assertEqual(intents[0]["canceled_turns"], 1)
            self.assertTrue(intents[0]["interrupted_or_error"])

    def test_truncated_output_bytes_duplicate_reads_failed_retries_and_boundary_checks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            conv_id = "44444444-4444-4444-4444-444444444444"
            step_out = brain / conv_id / ".system_generated" / "steps" / "3" / "output.txt"
            step_out.parent.mkdir(parents=True, exist_ok=True)
            step_out.write_bytes(b"X" * 24576)

            target_file = _fake_home_path("repo/src/engine.py")
            _write_transcript(
                brain,
                conv_id,
                [
                    {
                        "step_index": 1,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:00+08:00",
                        "content": "Debug engine",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:01+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 160000,
                        "output_tokens": 50,
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": json.dumps(target_file), "StartLine": "1", "EndLine": "100"}},
                            {"name": "read_file", "args": {"Path": json.dumps(target_file), "StartLine": "1", "EndLine": "100"}},
                            {"name": "run_command", "args": {"CommandLine": json.dumps("pytest tests/test_core.py")}},
                            {"name": "run_command", "args": {"CommandLine": json.dumps("pytest tests/test_core.py")}},
                        ],
                    },
                    {
                        "step_index": 3,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:02+08:00",
                        "truncated_fields": ["content"],
                        "content": "Created At: 2026-12-30T10:00:02+08:00\nCompleted At: 2026-12-30T10:00:04+08:00\nShowing lines 1-100",
                    },
                    {
                        "step_index": 4,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:05+08:00",
                        "content": "Created At: 2026-12-30T10:00:05+08:00\nCompleted At: 2026-12-30T10:00:06+08:00\nShowing lines 1-100",
                    },
                    {
                        "step_index": 5,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:07+08:00",
                        "content": "Command exited with code 1.\nTraceback failed",
                    },
                    {
                        "step_index": 6,
                        "type": "GENERIC",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:10+08:00",
                        "content": "Command exited with code 2.\nStill failing",
                    },
                    {
                        "step_index": 7,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:12+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 9000,
                        "cache_read_tokens": 255000,
                        "output_tokens": 100,
                        "content": "Summary",
                    },
                    {
                        "step_index": 8,
                        "type": "CHECKPOINT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:15+08:00",
                        "input_tokens": 2000,
                        "cache_read_tokens": 260000,
                        "output_tokens": 5000,
                        "content": "compacted",
                    },
                ],
            )
            transcript = brain / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
            proc = self._run("--input", str(transcript), "--top-n", "5", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)

            waste = data["waste_diagnostics"]
            # Truncated output resolved to exact 24576 bytes + next_uncached_input_delta == 8000
            bloat = waste["top_tool_bloat"]
            self.assertGreaterEqual(len(bloat), 1)
            self.assertEqual(bloat[0]["step_index"], 3)
            self.assertEqual(bloat[0]["output_bytes"], 24576)
            self.assertEqual(bloat[0]["next_uncached_input_delta"], 8000)
            self.assertNotIn(_fake_home_path("repo"), proc.stdout)

            # Duplicate read detected
            dups = waste["duplicate_file_reads"]
            self.assertEqual(len(dups), 1)
            self.assertEqual(dups[0]["read_count"], 2)
            self.assertNotIn(_fake_home_path("repo"), dups[0]["path_preview"])

            # Failed command retry cluster detected
            retries = waste["failed_command_retries"]
            self.assertEqual(len(retries), 1)
            self.assertEqual(retries[0]["fail_count"], 2)
            self.assertTrue(retries[0]["is_retry_cluster"])
            self.assertEqual(retries[0]["exit_codes"], [1, 2])

            # Compaction & context pressure
            cp = waste["compaction_and_context_pressure"]
            self.assertEqual(cp["main_peak_prompt"], 264000)
            self.assertEqual(cp["turns_over_150k"], 2)
            self.assertEqual(cp["turns_over_250k"], 1)
            self.assertEqual(cp["checkpoint_count"], 1)

            # Main agent boundary checks
            bc = waste["main_agent_boundary_checks"]
            self.assertEqual(bc["direct_read_file_count"], 2)
            self.assertEqual(bc["direct_run_command_count"], 2)
            self.assertEqual(bc["large_tool_output_count"], 1)

    def test_claude_code_adapter_accounting(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "claude.jsonl"
            _write_jsonl(
                p,
                [
                    {
                        "type": "user",
                        "timestamp": "2026-12-30T09:00:00Z",
                        "message": {"role": "user", "content": "Hello"},
                    },
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-30T09:00:02Z",
                        "message": {
                            "model": "claude-sonnet-4-20250514",
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 800,
                                "cache_creation_input_tokens": 100,
                                "output_tokens": 50,
                            },
                            "content": [{"type": "text", "text": "Hi"}],
                        },
                    },
                ],
            )
            proc = self._run("--input", str(p), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["meta"]["detected_format"], "claude_code")
            self.assertEqual(data["meta"]["measurement_mode"], "exact")
            main = data["token_summary"]["main"]
            self.assertEqual(main["uncached_input"], 100)
            self.assertEqual(main["cached_input"], 800)
            self.assertEqual(main["cache_write"], 100)
            self.assertEqual(main["total_prompt"], 1000)
            self.assertAlmostEqual(main["overall_cache_hit_rate"], 0.8, places=4)
            self.assertEqual(main["output"], 50)

    def test_codex_rollout_adapter_subtracts_cached_from_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "rollout-2026.jsonl"
            _write_jsonl(
                p,
                [
                    {
                        "timestamp": "2026-12-30T09:00:00Z",
                        "type": "session_meta",
                        "payload": {"model": "gpt-5-codex"},
                    },
                    {
                        "timestamp": "2026-12-30T09:00:05Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 10000,
                                    "cached_input_tokens": 7500,
                                    "output_tokens": 400,
                                },
                                "total_token_usage": {
                                    "input_tokens": 10000,
                                    "cached_input_tokens": 7500,
                                    "output_tokens": 400,
                                },
                            },
                        },
                    },
                    {
                        "timestamp": "2026-12-30T09:00:20Z",
                        "type": "event_msg",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 12000,
                                    "cached_input_tokens": 10000,
                                    "output_tokens": 600,
                                },
                                "total_token_usage": {
                                    "input_tokens": 22000,
                                    "cached_input_tokens": 17500,
                                    "output_tokens": 1000,
                                },
                            },
                        },
                    },
                ],
            )
            proc = self._run("--input", str(p), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["meta"]["detected_format"], "codex_rollout")
            self.assertEqual(data["meta"]["measurement_mode"], "exact")
            main = data["token_summary"]["main"]
            # uncached = (10000-7500) + (12000-10000) = 4500
            self.assertEqual(main["uncached_input"], 4500)
            self.assertEqual(main["cached_input"], 17500)
            self.assertEqual(main["total_prompt"], 22000)
            self.assertEqual(main["output"], 1000)
            self.assertAlmostEqual(main["overall_cache_hit_rate"], 17500 / 22000, places=4)

    def test_missing_linked_transcript_degrades_to_estimated_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            session = root / "session.jsonl"
            brain = root / "empty_brain"
            brain.mkdir()
            _write_jsonl(
                session,
                [
                    {
                        "type": "meta",
                        "session_id": "sess-miss",
                        "acp_session_id": "99999999-9999-9999-9999-999999999999",
                        "created_at_ms": 1798600000000,
                        "updated_at_ms": 1798600060000,
                    },
                    {"type": "user", "seq": 1, "ts_ms": 1798600001000, "text": "Hello"},
                ],
            )
            proc = self._run("--input", str(session), "--brain-root", str(brain), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["meta"]["measurement_mode"], "estimated_only")
            self.assertEqual(len(data["meta"]["linked_transcripts"]["missing"]), 1)
            self.assertEqual(data["token_summary"]["grand_total"]["total_prompt"], 0)
            self.assertEqual(data["token_summary"]["grand_total"]["output"], 0)

    def test_fail_closed_inputs_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # 1. Missing file
            p_missing = self._run("--input", str(root / "nope.jsonl"), "--json")
            self.assertEqual(p_missing.returncode, 1)
            self.assertIn("error", json.loads(p_missing.stdout))

            # 2. Directory
            p_dir = self._run("--input", str(root), "--json")
            self.assertEqual(p_dir.returncode, 1)
            self.assertIn("error", json.loads(p_dir.stdout))

            # 3. Symlink
            target = root / "real.jsonl"
            _write_jsonl(target, [{"type": "USER_INPUT", "content": "hi"}])
            sym = root / "link.jsonl"
            os.symlink(target, sym)
            p_sym = self._run("--input", str(sym), "--json")
            self.assertEqual(p_sym.returncode, 1)
            self.assertIn("error", json.loads(p_sym.stdout))

            # 4. Invalid CLI threshold
            p_bad = self._run("--input", str(target), "--cache-cliff-drop", "1.5", "--json")
            self.assertEqual(p_bad.returncode, 1)
            self.assertIn("error", json.loads(p_bad.stdout))

            # 5. Secret & home path redaction in preview
            secret_file = root / "secret.jsonl"
            secret_tok = _fake_api_key()
            bearer_tok = _fake_bearer()
            home_p = _fake_home_path("secret_dir/file.txt")
            _write_jsonl(
                secret_file,
                [
                    {
                        "step_index": 1,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:00Z",
                        "content": f"Check {home_p} with {secret_tok} and {bearer_tok}",
                    }
                ],
            )
            p_sec = self._run("--input", str(secret_file), "--json")
            self.assertEqual(p_sec.returncode, 0, p_sec.stderr)
            self.assertNotIn(secret_tok, p_sec.stdout)
            self.assertNotIn(bearer_tok.split()[1], p_sec.stdout)
            self.assertNotIn(_fake_home_path("secret_dir"), p_sec.stdout)

    def test_help_advertises_mode_flag(self) -> None:
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--mode", proc.stdout)
        self.assertIn("trace", proc.stdout)
        self.assertIn("full", proc.stdout)

    def test_trace_mode_parallel_batches_bursts_splits_and_granularity(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            brain = root / "brain"
            main_id = "aaaaaaaa-1111-1111-1111-111111111111"
            # Parallel batch 1 (step 2): two dev-core calls
            c1 = "bbbbbbbb-1111-1111-1111-111111111111"
            c2 = "bbbbbbbb-2222-2222-2222-222222222222"
            # Sequential burst (steps 10, 13, 16): <= 90s apart, single-dispatch each
            c3 = "bbbbbbbb-3333-3333-3333-333333333333"
            c4 = "bbbbbbbb-4444-4444-4444-444444444444"
            c5 = "bbbbbbbb-5555-5555-5555-555555555555"
            # Watch split signal (2 calls, 2 distinct roles) + giant long-lived subagent
            c6 = "cccccccc-1111-1111-1111-111111111111"
            c7 = "cccccccc-2222-2222-2222-222222222222"
            # Normal repeated type (2 calls, same role -> duplicate_role_dispatches) + neon over-tier
            c8 = "dddddddd-1111-1111-1111-111111111111"
            c9 = "dddddddd-2222-2222-2222-222222222222"

            def spawn_generic(step_idx: int, ts: str, cid: str) -> dict:
                return {
                    "step_index": step_idx,
                    "type": "GENERIC",
                    "status": "DONE",
                    "created_at": ts,
                    "content": (
                        f"Created At: {ts}\nCompleted At: {ts}\n"
                        f'{{"conversationId": "{cid}"}}'
                    ),
                }

            _write_transcript(
                brain,
                main_id,
                [
                    {
                        "step_index": 1,
                        "type": "USER_INPUT",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:00Z",
                        "content": "Run multi-agent sprint",
                    },
                    {
                        "step_index": 2,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:10Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("dev-core"),
                                    "Role": json.dumps("Parser Builder"),
                                    "Model": json.dumps("Gemini Helium (High)"),
                                    "Prompt": json.dumps("Build parser"),
                                },
                            },
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("dev-core"),
                                    "Role": json.dumps("Storage Builder"),
                                    "Model": json.dumps("Gemini Helium (High)"),
                                    "Prompt": json.dumps("Build storage"),
                                },
                            },
                        ],
                    },
                    spawn_generic(3, "2026-12-30T10:00:11Z", c1),
                    spawn_generic(4, "2026-12-30T10:00:11Z", c2),
                    # Single-dispatch burst: steps 10, 13, 16 at +20s, +50s, +80s from prior
                    {
                        "step_index": 10,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:03:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1500,
                        "cache_read_tokens": 0,
                        "output_tokens": 80,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("dev-core"),
                                    "Role": json.dumps("CLI Builder"),
                                    "Model": json.dumps("Gemini Neon (High)"),
                                    "Prompt": json.dumps(f"Build CLI with {_fake_api_key()}"),
                                },
                            }
                        ],
                    },
                    spawn_generic(11, "2026-12-30T10:03:01Z", c3),
                    {
                        "step_index": 13,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:03:45Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1200,
                        "cache_read_tokens": 3000,
                        "output_tokens": 80,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("dev-core"),
                                    "Role": json.dumps("Parser Builder"),
                                    "Model": json.dumps("Gemini Helium (High)"),
                                    "Prompt": json.dumps("Patch parser"),
                                },
                            }
                        ],
                    },
                    spawn_generic(14, "2026-12-30T10:03:46Z", c4),
                    {
                        "step_index": 16,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:04:20Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1300,
                        "cache_read_tokens": 3200,
                        "output_tokens": 80,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("review-ui"),
                                    "Role": json.dumps(f"Visual Check {_fake_home_path('x')}"),
                                    "Model": json.dumps("Gemini Helium (High)"),
                                    "Prompt": json.dumps("Check UI"),
                                },
                            }
                        ],
                    },
                    spawn_generic(17, "2026-12-30T10:04:21Z", c6),
                    # Outside burst (>90s gap)
                    {
                        "step_index": 20,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:10:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 2000,
                        "cache_read_tokens": 0,
                        "output_tokens": 90,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("review-ui"),
                                    "Role": json.dumps("Contrast Auditor"),
                                    "Model": json.dumps("Gemini Helium (High)"),
                                    "Prompt": json.dumps("Check contrast"),
                                },
                            }
                        ],
                    },
                    spawn_generic(21, "2026-12-30T10:10:01Z", c7),
                    {
                        "step_index": 25,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:15:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 900,
                        "cache_read_tokens": 4000,
                        "output_tokens": 60,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("note-vault"),
                                    "Role": json.dumps("Vault Sync"),
                                    "Model": json.dumps("Gemini Neon (High)"),
                                    "Prompt": json.dumps("Sync note"),
                                },
                            },
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("note-vault"),
                                    "Role": json.dumps("Vault Sync"),
                                    "Model": json.dumps("Gemini Hydrogen (Medium)"),
                                    "Prompt": json.dumps("Sync note again"),
                                },
                            },
                        ],
                    },
                    spawn_generic(26, "2026-12-30T10:15:01Z", c8),
                    spawn_generic(27, "2026-12-30T10:15:01Z", c9),
                    {
                        "step_index": 30,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:20:00Z",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 500,
                        "cache_read_tokens": 5000,
                        "output_tokens": 50,
                        "tool_calls": [
                            {
                                "name": "invoke_subagent",
                                "args": {
                                    "TypeName": json.dumps("dev-aux"),
                                    "Role": json.dumps("Tiny Helper"),
                                    "Model": json.dumps("Gemini Hydrogen (Medium)"),
                                    "Prompt": json.dumps("Missing transcript"),
                                },
                            }
                        ],
                    },
                    spawn_generic(31, "2026-12-30T10:20:01Z", c5),
                ],
            )

            # c1: 3 turns normal
            _write_transcript(
                brain,
                c1,
                [
                    {"step_index": i, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": f"2026-12-30T10:00:2{i}Z", "model": "gemini-helium-high", "input_tokens": 1000, "cache_read_tokens": 0 if i <= 2 else 1000, "output_tokens": 50}
                    for i in range(1, 4)
                ],
            )
            # c2: tiny (2 turns)
            _write_transcript(
                brain,
                c2,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:00:20Z", "model": "gemini-helium-high", "input_tokens": 500, "cache_read_tokens": 1000, "output_tokens": 30},
                    {"step_index": 2, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:00:25Z", "model": "gemini-helium-high", "input_tokens": 400, "cache_read_tokens": 1500, "output_tokens": 30},
                ],
            )
            # c3: short neon (1 turn) -> tiny + over_tiered
            _write_transcript(
                brain,
                c3,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:03:05Z", "model": "gemini-4-neon-high", "input_tokens": 600, "cache_read_tokens": 0, "output_tokens": 40},
                ],
            )
            # c4: 80 turns giant long-lived (by turns)
            _write_transcript(
                brain,
                c4,
                [
                    {"step_index": i, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:04:00Z", "model": "gemini-helium-high", "input_tokens": 100, "cache_read_tokens": 900, "output_tokens": 10}
                    for i in range(1, 81)
                ],
            )
            # c5 intentionally missing transcript
            # c6: giant by peak prompt >= 250k
            _write_transcript(
                brain,
                c6,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:04:30Z", "model": "gemini-helium-high", "input_tokens": 5000, "cache_read_tokens": 250000, "output_tokens": 100},
                ],
            )
            # c7: 3 turns normal
            _write_transcript(
                brain,
                c7,
                [
                    {"step_index": i, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:10:05Z", "model": "gemini-helium-high", "input_tokens": 300, "cache_read_tokens": 1000, "output_tokens": 20}
                    for i in range(1, 4)
                ],
            )
            # c8: note-vault using neon (over_tiered by low-complexity role)
            _write_transcript(
                brain,
                c8,
                [
                    {"step_index": i, "type": "PLANNER_RESPONSE", "status": "DONE", "created_at": "2026-12-30T10:15:10Z", "model": "gemini-4-neon-high", "input_tokens": 200, "cache_read_tokens": 500, "output_tokens": 20}
                    for i in range(1, 8)
                ],
            )
            # c9: canceled tiny turn
            _write_transcript(
                brain,
                c9,
                [
                    {"step_index": 1, "type": "PLANNER_RESPONSE", "status": "CANCELED", "created_at": "2026-12-30T10:15:12Z", "model": "gemini-hydrogen-medium", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                ],
            )

            main_path = brain / main_id / ".system_generated" / "logs" / "transcript.jsonl"
            proc_trace = self._run("--input", str(main_path), "--brain-root", str(brain), "--mode", "trace", "--json")
            self.assertEqual(proc_trace.returncode, 0, proc_trace.stderr)
            data = json.loads(proc_trace.stdout)

            # Check top-level trace keys (compact, no heavy full-mode keys)
            self.assertEqual(
                set(data.keys()),
                {"meta", "dispatch_timeline", "parallelism_audit", "split_signals", "granularity_and_routing_audit"},
            )
            self.assertNotIn(_fake_home_path("x"), proc_trace.stdout)
            self.assertNotIn(_fake_api_key(), proc_trace.stdout)

            # Meta
            self.assertEqual(data["meta"]["total_subagent_invocations"], 9)
            self.assertEqual(data["meta"]["unique_type_names"], 4)
            self.assertEqual(data["meta"]["measurement_mode"], "mixed")

            # Parallel batch IDs
            tl = data["dispatch_timeline"]
            self.assertEqual(len(tl), 9)
            self.assertEqual(tl[0]["parallel_batch_id"], tl[1]["parallel_batch_id"])
            self.assertNotEqual(tl[1]["parallel_batch_id"], tl[2]["parallel_batch_id"])
            self.assertEqual(tl[6]["parallel_batch_id"], tl[7]["parallel_batch_id"])
            by_cid = {item["conversation_id"]: item for item in tl}
            self.assertEqual(by_cid[c5]["status"], "missing")
            self.assertEqual(by_cid[c9]["status"], "canceled")

            # Parallelism audit
            pa = data["parallelism_audit"]
            self.assertEqual(pa["total_batches"], 7)
            self.assertEqual(pa["parallel_batches"], 2)
            self.assertEqual(pa["single_dispatch_batches"], 5)
            self.assertEqual(pa["max_batch_concurrency"], 2)
            self.assertAlmostEqual(pa["avg_batch_size"], round(9 / 7, 2), places=2)
            self.assertEqual(len(pa["sequential_bursts"]), 1)
            burst = pa["sequential_bursts"][0]
            self.assertEqual(burst["step_indices"], [10, 13, 16])
            self.assertEqual(burst["type_names"], ["dev-core", "dev-core", "review-ui"])

            # Split signals
            splits = {s["type_name"]: s for s in data["split_signals"]}
            self.assertEqual(set(splits.keys()), {"dev-core", "review-ui", "note-vault"})
            self.assertEqual(splits["dev-core"]["invocations"], 4)
            self.assertEqual(splits["dev-core"]["distinct_role_count"], 3)
            self.assertEqual(splits["dev-core"]["signal_level"], "strong")
            self.assertEqual(splits["review-ui"]["invocations"], 2)
            self.assertEqual(splits["review-ui"]["distinct_role_count"], 2)
            self.assertEqual(splits["review-ui"]["signal_level"], "watch")
            self.assertEqual(splits["note-vault"]["invocations"], 2)
            self.assertEqual(splits["note-vault"]["distinct_role_count"], 1)
            self.assertEqual(splits["note-vault"]["signal_level"], "normal")

            # Granularity & routing audit
            gra = data["granularity_and_routing_audit"]
            tiny_ids = {x["conversation_id"] for x in gra["tiny_dispatches"]}
            self.assertIn(c2, tiny_ids)
            self.assertIn(c3, tiny_ids)
            self.assertIn(c6, tiny_ids)
            self.assertIn(c9, tiny_ids)
            self.assertNotIn(c5, tiny_ids)  # missing transcript is not flagged as tiny

            giant_ids = {x["conversation_id"] for x in gra["giant_long_lived_subagents"]}
            self.assertEqual(giant_ids, {c4, c6})

            dups = {(d["type_name"], d["role"]): d for d in gra["duplicate_role_dispatches"]}
            self.assertIn(("dev-core", "Parser Builder"), dups)
            self.assertEqual(dups[("dev-core", "Parser Builder")]["count"], 2)
            self.assertIn(("note-vault", "Vault Sync"), dups)
            self.assertEqual(dups[("note-vault", "Vault Sync")]["count"], 2)

            over_ids = {x["conversation_id"] for x in gra["over_tiered_dispatches"]}
            self.assertIn(c3, over_ids)
            self.assertIn(c8, over_ids)
            self.assertNotIn(c1, over_ids)

            # Backward-compatible full mode includes trace_audit and P2 zero-cache stats
            proc_full = self._run("--input", str(main_path), "--brain-root", str(brain), "--json")
            self.assertEqual(proc_full.returncode, 0, proc_full.stderr)
            full_data = json.loads(proc_full.stdout)
            self.assertIn("trace_audit", full_data)
            self.assertEqual(full_data["trace_audit"]["meta"]["total_subagent_invocations"], 9)

            cz = full_data["cache_curve"]["consecutive_zero_cache_turns"]
            self.assertEqual(cz["max_streak"], 2)
            self.assertEqual(cz["total_zero_cache_turns"], 3)
            self.assertEqual(cz["uncached_tokens_total"], 4500)

            sz = full_data["cache_curve"]["subagent_zero_cache_turns"]
            self.assertEqual(sz["total_zero_cache_turns"], 4)  # c1(2) + c3(1) + c9(1)
            self.assertEqual(sz["uncached_tokens_total"], 2700)  # 2000 + 600 + 100
            self.assertEqual(sz["max_streak_any_subagent"], 2)

    def test_trace_mode_empty_subagents_and_text_mode(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "solo.jsonl"
            _write_jsonl(
                p,
                [
                    {
                        "step_index": 1,
                        "type": "PLANNER_RESPONSE",
                        "status": "DONE",
                        "created_at": "2026-12-30T10:00:00Z",
                        "model": "gemini-4-helium-high",
                        "input_tokens": 200,
                        "cache_read_tokens": 800,
                        "output_tokens": 20,
                    }
                ],
            )
            proc = self._run("--input", str(p), "--mode", "trace", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["dispatch_timeline"], [])
            self.assertEqual(data["parallelism_audit"]["total_batches"], 0)
            self.assertEqual(data["parallelism_audit"]["avg_batch_size"], 0.0)
            self.assertEqual(data["split_signals"], [])
            self.assertEqual(data["granularity_and_routing_audit"]["tiny_dispatches"], [])

            proc_txt = self._run("--input", str(p), "--mode", "trace")
            self.assertEqual(proc_txt.returncode, 0, proc_txt.stderr)
            self.assertIn("mode=exact", proc_txt.stdout)
            self.assertIn("invocations=0", proc_txt.stdout)


if __name__ == "__main__":
    unittest.main()
