#!/usr/bin/env python3
"""Adversarial unit tests for core/skills/token-harness-audit/scripts/daily_token_report.py."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import stat
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = (
    REPO_ROOT
    / "core"
    / "skills"
    / "token-harness-audit"
    / "scripts"
    / "daily_token_report.py"
)


def _write_jsonl(path: Path, records: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            if isinstance(rec, str):
                fh.write(rec + "\n")
            else:
                fh.write(json.dumps(rec, ensure_ascii=False) + "\n")


def _write_ag_transcript(root: Path, cid: str, records: list[dict | str]) -> Path:
    path = root / cid / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(path, records)
    return path


def _fake_api_key() -> str:
    return "".join(["s", "k", "-", "test", "ABCD1234EFGH5678IJKL9012"])


def _fake_bearer() -> str:
    return " ".join(["Bearer", "eyJhbGciOi" + "JtestTokenValue123456789"])


def _fake_home_path(suffix: str) -> str:
    return "/" + "Users" + "/" + "exampleuser" + "/" + suffix


class TestDailyTokenReport(unittest.TestCase):
    def _run(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, str(SCRIPT_PATH), *args],
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )

    def test_script_is_executable_and_help_advertises_json(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"Missing script: {SCRIPT_PATH}")
        mode = os.lstat(SCRIPT_PATH).st_mode
        self.assertTrue(mode & stat.S_IXUSR, "daily_token_report.py must be executable")
        proc = self._run("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for flag in (
            "--date",
            "--source",
            "--root",
            "--tz-offset",
            "--format",
            "--json",
            "--top-models",
            "--low-cache-min-tokens",
            "--low-cache-min-hit-rate",
        ):
            self.assertIn(flag, proc.stdout)

    def test_antigravity_exact_math_recursive_rollup_cycle_and_overlap_dedup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            root_a = "aaaaaaaa-1111-1111-1111-111111111111"
            root_b = "bbbbbbbb-1111-1111-1111-111111111111"
            child_shared = "cccccccc-2222-2222-2222-222222222222"
            grand_child = "dddddddd-3333-3333-3333-333333333333"

            _write_ag_transcript(
                root,
                root_a,
                [
                    {
                        "type": "USER_INPUT",
                        "created_at": "2026-12-30T10:00:00+08:00",
                        "content": "<USER_REQUEST>Build report | check totals</USER_REQUEST>",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:00:05+08:00",
                        "model": "gemini-4-neon-high",
                        "input_tokens": 1000,
                        "cache_read_tokens": 9000,
                        "output_tokens": 200,
                    },
                    # Checkpoint must NOT be double-counted into turn totals
                    {
                        "type": "CHECKPOINT",
                        "created_at": "2026-12-30T10:00:06+08:00",
                        "input_tokens": 999999,
                        "cache_read_tokens": 999999,
                        "output_tokens": 999999,
                    },
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:00:10+08:00",
                        "content": (
                            "Created At: 2026-12-30T10:00:10+08:00\n"
                            "Completed At: 2026-12-30T10:00:11+08:00\n"
                            f'Created the following subagent: {{"conversationId": "{child_shared}"}}'
                        ),
                    },
                ],
            )
            _write_ag_transcript(
                root,
                root_b,
                [
                    {
                        "type": "USER_INPUT",
                        "created_at": "2026-12-30T11:00:00+08:00",
                        "content": "Second session",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T11:00:05+08:00",
                        "model": "gemini-4-helium-high",
                        "input_tokens": 500,
                        "cache_read_tokens": 500,
                        "output_tokens": 100,
                    },
                    # Structured tool_result payload spawn edge
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T11:00:10+08:00",
                        "tool_result": {"conversationId": child_shared},
                    },
                ],
            )
            _write_ag_transcript(
                root,
                child_shared,
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:01:00+08:00",
                        "model": "gemini-4-hydrogen-medium",
                        "input_tokens": 400,
                        "cache_read_tokens": 1600,
                        "output_tokens": 50,
                    },
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:01:10+08:00",
                        "content": f'Created the following subagent: {{"conversationId": "{grand_child}"}}',
                    },
                    # Cycle back to root_a must be guarded
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:01:12+08:00",
                        "content": f'Created the following subagent: {{"conversationId": "{root_a}"}}',
                    },
                ],
            )
            _write_ag_transcript(
                root,
                grand_child,
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:02:00+08:00",
                        "model": "gemini-4-hydrogen-medium",
                        "input_tokens": 100,
                        "cache_read_tokens": 900,
                        "output_tokens": 25,
                    },
                    # Cycle back to child_shared
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:02:05+08:00",
                        "content": f'Created the following subagent: {{"conversationId": "{child_shared}"}}',
                    },
                ],
            )

            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "antigravity",
                "--root",
                str(root),
                "--tz-offset",
                "+08:00",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)

            self.assertEqual(data["date"], "2026-12-30")
            self.assertEqual(data["tz_offset"], "+08:00")
            self.assertEqual(data["measurement_mode"], "exact")
            self.assertEqual(data["session_count"], 2)

            # Grand totals must deduplicate shared child + grandchild!
            # main_only: A (1000+9000+200=10200) + B (500+500+100=1100) = 11300
            # shared child: 400+1600+50 = 2050
            # grandchild: 100+900+25 = 1025
            # rollup deduped = 14375
            gm = data["grand_totals"]["main_only"]
            gr = data["grand_totals"]["rollup_with_subagents"]
            self.assertEqual(gm["total_tokens"], 11300)
            self.assertEqual(gr["uncached_input"], 1000 + 500 + 400 + 100)
            self.assertEqual(gr["cache_read"], 9000 + 500 + 1600 + 900)
            self.assertEqual(gr["cache_write"], 0)
            self.assertEqual(gr["output_tokens"], 200 + 100 + 50 + 25)
            self.assertEqual(gr["total_tokens"], 14375)
            self.assertEqual(gr["active_billable"], 2000 + 375)

            overlaps = {item["child_id"]: item["root_ids"] for item in data["cross_session_overlap"]}
            self.assertEqual(overlaps[child_shared], [root_a, root_b])
            self.assertEqual(overlaps[grand_child], [root_a, root_b])

            # Sessions sorted by (-rollup.total_tokens, id)
            self.assertEqual(data["sessions"][0]["id"], root_a)
            self.assertEqual(data["sessions"][0]["subagent_count"], 2)
            self.assertEqual(data["sessions"][0]["rollup"]["total_tokens"], 10200 + 2050 + 1025)
            self.assertEqual(data["sessions"][0]["title"], "Build report | check totals")
            self.assertEqual(data["sessions"][1]["id"], root_b)
            self.assertEqual(data["sessions"][1]["subagent_count"], 2)

    def test_anti_sender_upward_crawl_and_anti_stdout_false_spawn(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_id = "11111111-1111-1111-1111-111111111111"
            other_id = "22222222-2222-2222-2222-222222222222"
            child_id = "33333333-3333-3333-3333-333333333333"

            _write_ag_transcript(
                root,
                parent_id,
                [
                    {
                        "type": "USER_INPUT",
                        "created_at": "2026-12-30T10:00:00+08:00",
                        "content": "Parent root",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:00:01+08:00",
                        "model": "gemini-4-neon",
                        "input_tokens": 100,
                        "cache_read_tokens": 900,
                        "output_tokens": 50,
                    },
                    # Command stdout containing a JSON snippet with conversationId must NOT create a spawn edge!
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:00:02+08:00",
                        "content": (
                            "Command exited with code 0.\n"
                            f'Command output:\n{{"conversationId": "{other_id}"}}\n'
                        ),
                    },
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:00:03+08:00",
                        "content": (
                            f'Some log prefix Created the following subagent: {{"conversationId": "{other_id}"}}'
                        ),
                    },
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T10:00:04+08:00",
                        "content": f'Created the following subagent: {{"conversationId": "{child_id}"}}',
                    },
                ],
            )
            _write_ag_transcript(
                root,
                other_id,
                [
                    {
                        "type": "USER_INPUT",
                        "created_at": "2026-12-30T10:05:00+08:00",
                        "content": "Independent session",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:05:01+08:00",
                        "model": "gemini-4-helium",
                        "input_tokens": 200,
                        "cache_read_tokens": 800,
                        "output_tokens": 40,
                    },
                    # SYSTEM_MESSAGE sender= must NOT crawl upward or create spawn edge
                    {
                        "type": "SYSTEM_MESSAGE",
                        "created_at": "2026-12-30T10:05:02+08:00",
                        "content": f"[Message] sender={parent_id} hello",
                    },
                ],
            )
            _write_ag_transcript(
                root,
                child_id,
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:00:10+08:00",
                        "model": "gemini-4-hydrogen",
                        "input_tokens": 50,
                        "cache_read_tokens": 150,
                        "output_tokens": 10,
                    },
                    {
                        "type": "SYSTEM_MESSAGE",
                        "created_at": "2026-12-30T10:00:11+08:00",
                        "content": f"[Message] sender={other_id} reply",
                    },
                ],
            )

            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "antigravity",
                "--root",
                str(root),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["session_count"], 2)
            self.assertEqual(data["cross_session_overlap"], [])
            by_id = {s["id"]: s for s in data["sessions"]}
            self.assertEqual(by_id[parent_id]["subagent_count"], 1)
            self.assertEqual(by_id[parent_id]["rollup"]["total_tokens"], 1050 + 210)
            self.assertEqual(by_id[other_id]["subagent_count"], 0)
            self.assertEqual(by_id[other_id]["rollup"]["total_tokens"], 1040)

    def test_missing_spawned_child_sets_estimated_only(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            parent_id = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
            missing_id = "99999999-9999-9999-9999-999999999999"
            _write_ag_transcript(
                root,
                parent_id,
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T12:00:00+08:00",
                        "model": "gemini-4-neon",
                        "input_tokens": 500,
                        "cache_read_tokens": 500,
                        "output_tokens": 100,
                    },
                    {
                        "type": "GENERIC",
                        "created_at": "2026-12-30T12:00:01+08:00",
                        "content": f'Created the following subagent: {{"conversationId": "{missing_id}"}}',
                    },
                ],
            )
            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "antigravity",
                "--root",
                str(root),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["measurement_mode"], "estimated_only")
            self.assertTrue(any(missing_id[:8] in w for w in data["warnings"]))

    def test_claude_cache_creation_and_subagent_rollup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            main_file = root / "claude-main-01.jsonl"
            sub_file = root / "claude-main-01" / "subagents" / "agent-sub-01.jsonl"
            _write_jsonl(
                main_file,
                [
                    {
                        "type": "user",
                        "sessionId": "claude-main-01",
                        "timestamp": "2026-12-30T09:00:00+08:00",
                        "message": {"content": [{"type": "text", "text": "Refactor parser"}]},
                    },
                    {
                        "type": "assistant",
                        "sessionId": "claude-main-01",
                        "timestamp": "2026-12-30T09:00:05+08:00",
                        "message": {
                            "model": "claude-sonnet-5",
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 800,
                                "cache_creation_input_tokens": 300,
                                "output_tokens": 50,
                            },
                        },
                    },
                ],
            )
            _write_jsonl(
                sub_file,
                [
                    {
                        "type": "assistant",
                        "sessionId": "claude-main-01",
                        "agentId": "agent-sub-01",
                        "timestamp": "2026-12-30T09:01:00+08:00",
                        "message": {
                            "model": "claude-haiku-5",
                            "usage": {
                                "input_tokens": 50,
                                "cache_read_input_tokens": 450,
                                "cache_creation_input_tokens": 100,
                                "output_tokens": 25,
                            },
                        },
                    },
                ],
            )

            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "claude",
                "--root",
                str(root),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["measurement_mode"], "exact")
            self.assertEqual(data["session_count"], 1)
            s = data["sessions"][0]
            self.assertEqual(s["source"], "claude")
            self.assertEqual(s["subagent_count"], 1)
            self.assertEqual(s["main"]["uncached_input"], 100)
            self.assertEqual(s["main"]["cache_read"], 800)
            self.assertEqual(s["main"]["cache_write"], 300)
            self.assertEqual(s["main"]["total_prompt"], 1200)
            self.assertEqual(s["main"]["active_billable"], 450)
            self.assertEqual(s["rollup"]["uncached_input"], 150)
            self.assertEqual(s["rollup"]["cache_read"], 1250)
            self.assertEqual(s["rollup"]["cache_write"], 400)
            self.assertEqual(s["rollup"]["total_prompt"], 1800)
            self.assertEqual(s["rollup"]["output_tokens"], 75)
            self.assertEqual(s["rollup"]["total_tokens"], 1875)
            self.assertEqual(s["rollup"]["active_billable"], 150 + 400 + 75)
            self.assertAlmostEqual(s["rollup"]["cache_hit_rate"], 1250 / 1800, places=5)

    def test_codex_no_double_count_and_total_usage_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            rollout_delta = root / "codex-delta.jsonl"
            _write_jsonl(
                rollout_delta,
                [
                    {
                        "type": "session_meta",
                        "timestamp": "2026-12-30T10:00:00+08:00",
                        "payload": {"id": "codex-session-1", "model": "gpt-5-codex"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-30T10:00:01+08:00",
                        "payload": {"type": "user_message", "message": "Fix tests"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-30T10:00:05+08:00",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 1000,
                                    "cached_input_tokens": 750,
                                    "output_tokens": 100,
                                },
                                "total_token_usage": {
                                    "input_tokens": 99999,
                                    "cached_input_tokens": 88888,
                                    "output_tokens": 777,
                                },
                            },
                        },
                    },
                    # Edge case: cached > input must clamp uncached_input to 0
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-30T10:00:08+08:00",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 100,
                                    "cached_input_tokens": 200,
                                    "output_tokens": 20,
                                }
                            },
                        },
                    },
                ],
            )
            rollout_total_only = root / "codex-total-only.jsonl"
            _write_jsonl(
                rollout_total_only,
                [
                    {
                        "type": "session_meta",
                        "timestamp": "2026-12-30T11:00:00+08:00",
                        "payload": {"id": "codex-session-2", "model": "o4-mini"},
                    },
                    {
                        "type": "token_count",
                        "timestamp": "2026-12-30T11:00:05+08:00",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 400,
                                "cached_input_tokens": 300,
                                "output_tokens": 50,
                            }
                        },
                    },
                    {
                        "type": "token_count",
                        "timestamp": "2026-12-30T11:00:10+08:00",
                        "info": {
                            "total_token_usage": {
                                "input_tokens": 1000,
                                "cached_input_tokens": 800,
                                "output_tokens": 120,
                            }
                        },
                    },
                ],
            )

            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "codex",
                "--root",
                str(root),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["session_count"], 2)
            by_id = {s["id"]: s for s in data["sessions"]}

            s1 = by_id["codex-session-1"]["rollup"]
            self.assertEqual(s1["uncached_input"], 250)  # 250 + clamp(100-200)=0
            self.assertEqual(s1["cache_read"], 950)  # 750 + 200
            self.assertEqual(s1["total_prompt"], 1200)
            self.assertEqual(s1["output_tokens"], 120)
            self.assertEqual(s1["total_tokens"], 1320)
            self.assertEqual(s1["active_billable"], 370)

            s2 = by_id["codex-session-2"]["rollup"]
            self.assertEqual(s2["uncached_input"], 200)
            self.assertEqual(s2["cache_read"], 800)
            self.assertEqual(s2["total_prompt"], 1000)
            self.assertEqual(s2["output_tokens"], 120)
            self.assertEqual(s2["total_tokens"], 1120)

    def test_pobbot_direct_usage_and_bridge_only_warning(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            direct_log = root / "pob-direct.jsonl"
            _write_jsonl(
                direct_log,
                [
                    {
                        "type": "meta",
                        "session_id": "pob-sess-01",
                        "created_at_ms": 1798600000000,
                    },
                    {
                        "type": "user",
                        "seq": 1,
                        "ts_ms": 1798600001000,
                        "text": "Summarize daily notes",
                    },
                    {
                        "type": "usage",
                        "timestamp": "2026-12-30T14:00:00+08:00",
                        "model": "pob-router",
                        "usage": {
                            "prompt_tokens": 2000,
                            "cached_tokens": 1500,
                            "cache_creation_tokens": 100,
                            "completion_tokens": 250,
                        },
                    },
                ],
            )
            bridge_only = root / "pob-bridge.jsonl"
            _write_jsonl(
                bridge_only,
                [
                    {
                        "type": "meta",
                        "session_id": "pob-bridge-02",
                        "acp_session_id": "eeeeeeee-eeee-eeee-eeee-eeeeeeeeeeee",
                        "created_at_ms": 1798600000000,
                    },
                    {
                        "type": "user",
                        "seq": 1,
                        "timestamp": "2026-12-30T15:00:00+08:00",
                        "text": "Bridge prompt without inline usage",
                    },
                ],
            )

            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "pobbot",
                "--root",
                str(root),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["session_count"], 1)
            self.assertEqual(data["measurement_mode"], "estimated_only")
            s = data["sessions"][0]
            self.assertEqual(s["id"], "pob-sess-01")
            self.assertEqual(s["source"], "pobbot")
            self.assertEqual(s["rollup"]["uncached_input"], 500)
            self.assertEqual(s["rollup"]["cache_read"], 1500)
            self.assertEqual(s["rollup"]["cache_write"], 100)
            self.assertEqual(s["rollup"]["total_prompt"], 2100)
            self.assertEqual(s["rollup"]["output_tokens"], 250)
            self.assertEqual(s["rollup"]["total_tokens"], 2350)
            self.assertEqual(s["rollup"]["active_billable"], 850)
            self.assertTrue(len(data["warnings"]) >= 1)

    def test_auto_mode_mixes_multiple_hosts_and_ignores_unknown_jsonl(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_ag_transcript(
                root,
                "12121212-1212-1212-1212-121212121212",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T08:00:00+08:00",
                        "model": "gemini-4-neon",
                        "input_tokens": 300,
                        "cache_read_tokens": 700,
                        "output_tokens": 100,
                    }
                ],
            )
            _write_jsonl(
                root / "claude.jsonl",
                [
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-30T08:01:00+08:00",
                        "message": {
                            "model": "claude-sonnet-5",
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 400,
                                "cache_creation_input_tokens": 50,
                                "output_tokens": 50,
                            },
                        },
                    }
                ],
            )
            _write_jsonl(
                root / "codex.jsonl",
                [
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-30T08:02:00+08:00",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 500,
                                    "cached_input_tokens": 400,
                                    "output_tokens": 50,
                                }
                            },
                        },
                    }
                ],
            )
            _write_jsonl(
                root / "noise.jsonl",
                [
                    {"foo": "bar"},
                    "not-json-at-all",
                ],
            )

            proc = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "auto",
                "--root",
                str(root),
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["measurement_mode"], "exact")
            self.assertEqual(data["session_count"], 3)
            sources = {s["source"] for s in data["sessions"]}
            self.assertEqual(sources, {"antigravity", "claude", "codex"})
            self.assertEqual(data["grand_totals"]["rollup_with_subagents"]["total_tokens"], 1100 + 600 + 550)

    def test_timezone_offset_boundary_filtering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_ag_transcript(
                root,
                "abababab-abab-abab-abab-abababababab",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T16:30:00Z",  # 2026-12-31 00:30 +08:00
                        "model": "gemini-4-neon",
                        "input_tokens": 1000,
                        "cache_read_tokens": 0,
                        "output_tokens": 100,
                    }
                ],
            )
            p_plus8 = self._run(
                "--date", "2026-12-31", "--tz-offset", "+08:00", "--root", str(root), "--json"
            )
            self.assertEqual(p_plus8.returncode, 0, p_plus8.stderr)
            self.assertEqual(json.loads(p_plus8.stdout)["session_count"], 1)

            p_utc = self._run(
                "--date", "2026-12-31", "--tz-offset", "+00:00", "--root", str(root), "--json"
            )
            self.assertEqual(p_utc.returncode, 0, p_utc.stderr)
            self.assertEqual(json.loads(p_utc.stdout)["session_count"], 0)

            p_utc_prev = self._run(
                "--date", "2026-12-30", "--tz-offset", "+00:00", "--root", str(root), "--json"
            )
            self.assertEqual(p_utc_prev.returncode, 0, p_utc_prev.stderr)
            self.assertEqual(json.loads(p_utc_prev.stdout)["session_count"], 1)

    def test_low_cache_warning_and_markdown_rendering(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_ag_transcript(
                root,
                "aaaa0000-0000-0000-0000-000000000001",
                [
                    {
                        "type": "USER_INPUT",
                        "created_at": "2026-12-30T10:00:00+08:00",
                        "content": f"Title | with pipe\nand secret {_fake_api_key()} and {_fake_bearer()} at {_fake_home_path('secret/file.txt')}",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T10:00:05+08:00",
                        "model": "gemini-4-neon",
                        "input_tokens": 2_000_000,
                        "cache_read_tokens": 3_000_000,
                        "output_tokens": 500_000,
                    },
                ],
            )
            _write_ag_transcript(
                root,
                "bbbb0000-0000-0000-0000-000000000002",
                [
                    {
                        "type": "USER_INPUT",
                        "created_at": "2026-12-30T11:00:00+08:00",
                        "content": "High cache session",
                    },
                    {
                        "type": "PLANNER_RESPONSE",
                        "created_at": "2026-12-30T11:00:05+08:00",
                        "model": "gemini-4-helium",
                        "input_tokens": 100_000,
                        "cache_read_tokens": 5_900_000,
                        "output_tokens": 100_000,
                    },
                ],
            )

            proc_json = self._run(
                "--date",
                "2026-12-30",
                "--root",
                str(root),
                "--low-cache-min-tokens",
                "5000000",
                "--low-cache-min-hit-rate",
                "0.90",
                "--json",
            )
            self.assertEqual(proc_json.returncode, 0, proc_json.stderr)
            raw = proc_json.stdout
            self.assertNotIn(_fake_api_key(), raw)
            self.assertNotIn("eyJhbGciOi", raw)
            self.assertNotIn("exampleuser", raw)

            data = json.loads(raw)
            by_id = {s["id"]: s for s in data["sessions"]}
            self.assertTrue(by_id["aaaa0000-0000-0000-0000-000000000001"]["low_cache_warning"])
            self.assertFalse(by_id["bbbb0000-0000-0000-0000-000000000002"]["low_cache_warning"])

            proc_md = self._run(
                "--date",
                "2026-12-30",
                "--root",
                str(root),
                "--format",
                "markdown",
            )
            self.assertEqual(proc_md.returncode, 0, proc_md.stderr)
            md = proc_md.stdout
            self.assertIn("Title \\| with pipe", md)
            self.assertIn("Total (deduped)", md)
            self.assertIn("LOW_CACHE", md)
            self.assertNotIn(_fake_api_key(), md)
            self.assertNotIn("exampleuser", md)

            # Empty day markdown
            proc_empty = self._run(
                "--date",
                "2026-12-01",
                "--root",
                str(root),
                "--format",
                "markdown",
            )
            self.assertEqual(proc_empty.returncode, 0, proc_empty.stderr)
            self.assertIn("No active sessions", proc_empty.stdout)

    def test_fail_closed_validation_and_symlink_skip(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            outside = root / "outside.jsonl"
            _write_jsonl(
                outside,
                [
                    {
                        "type": "assistant",
                        "timestamp": "2026-12-30T10:00:00+08:00",
                        "message": {
                            "model": "claude-sonnet-5",
                            "usage": {
                                "input_tokens": 100,
                                "cache_read_input_tokens": 100,
                                "cache_creation_input_tokens": 0,
                                "output_tokens": 10,
                            },
                        },
                    }
                ],
            )
            scan_dir = root / "scan"
            scan_dir.mkdir()
            link_file = scan_dir / "linked.jsonl"
            os.symlink(outside, link_file)
            link_dir = root / "link_dir"
            os.symlink(scan_dir, link_dir)

            # Symlinked transcript inside root must be skipped safely
            proc_skip = self._run(
                "--date",
                "2026-12-30",
                "--source",
                "claude",
                "--root",
                str(scan_dir),
                "--json",
            )
            self.assertEqual(proc_skip.returncode, 0, proc_skip.stderr)
            skip_data = json.loads(proc_skip.stdout)
            self.assertEqual(skip_data["session_count"], 0)
            self.assertTrue(any("symlink" in w.lower() for w in skip_data["warnings"]))

            # Symlinked root must fail closed with exit 1
            proc_sym_root = self._run(
                "--date", "2026-12-30", "--root", str(link_dir), "--json"
            )
            self.assertEqual(proc_sym_root.returncode, 1)
            self.assertFalse(json.loads(proc_sym_root.stdout)["ok"])

            # Bad date, tz offset, traversal, missing root, negative top-models, bad hit rate
            bad_cases = [
                ("--date", "2026-02-30", "--root", str(scan_dir), "--json"),
                ("--date", "2026/12/30", "--root", str(scan_dir), "--json"),
                ("--date", "2026-12-30", "--tz-offset", "+15:00", "--root", str(scan_dir), "--json"),
                ("--date", "2026-12-30", "--tz-offset", "+08:60", "--root", str(scan_dir), "--json"),
                ("--date", "2026-12-30", "--root", str(scan_dir / ".." / "scan"), "--json"),
                ("--date", "2026-12-30", "--root", str(root / "does-not-exist"), "--json"),
                ("--date", "2026-12-30", "--root", str(outside), "--json"),
                ("--date", "2026-12-30", "--root", str(scan_dir), "--top-models", "-1", "--json"),
                ("--date", "2026-12-30", "--root", str(scan_dir), "--low-cache-min-tokens", "-5", "--json"),
                ("--date", "2026-12-30", "--root", str(scan_dir), "--low-cache-min-hit-rate", "1.5", "--json"),
            ]
            for args in bad_cases:
                with self.subTest(args=args):
                    proc = self._run(*args)
                    self.assertEqual(proc.returncode, 1, f"Expected exit 1 for {args}: {proc.stdout} {proc.stderr}")
                    err_obj = json.loads(proc.stdout)
                    self.assertFalse(err_obj["ok"])
                    self.assertNotIn("exampleuser", proc.stdout)

    def test_error_redacts_home_path_and_secret(self) -> None:
        fake_path = _fake_home_path(f"missing-{_fake_api_key()}")
        proc = self._run("--date", "2026-12-30", "--root", fake_path, "--json")
        self.assertEqual(proc.returncode, 1)
        self.assertNotIn("exampleuser", proc.stdout)
        self.assertNotIn(_fake_api_key(), proc.stdout)


def _load_module():
    spec = importlib.util.spec_from_file_location("daily_token_report_mod", SCRIPT_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules["daily_token_report_mod"] = mod
    spec.loader.exec_module(mod)
    return mod


class TestDailyTokenReportInProcess(unittest.TestCase):
    """In-process tests exercising full CLI, edge cases, and branches under stdlib tracing."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.mod = _load_module()

    def _call_main(self, *args: str) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = self.mod.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def test_in_process_all_hosts_and_markdown(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            ra = "10000000-0000-0000-0000-000000000001"
            rb = "20000000-0000-0000-0000-000000000002"
            rc = "30000000-0000-0000-0000-000000000003"
            rd = "40000000-0000-0000-0000-000000000004"

            _write_ag_transcript(
                root,
                ra,
                [
                    {"type": "USER_INPUT", "created_at": "2026-12-30T10:00:00Z", "content": "<USER_REQUEST>Alpha | Task</USER_REQUEST>"},
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:00:01Z", "model": "gemini-4-neon", "input_tokens": 1000, "cache_read_tokens": 9000, "output_tokens": 200},
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:00:02Z", "model": "gemini-4-neon", "input_tokens": "bad", "cache_read_tokens": 0, "output_tokens": 50},
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-29T10:00:00Z", "model": "gemini-4-neon", "input_tokens": 999, "cache_read_tokens": 0, "output_tokens": 1},
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:00:03Z", "input_tokens": 0, "cache_read_tokens": 0, "output_tokens": 0},
                    {"type": "GENERIC", "created_at": "2026-12-30T10:00:04Z", "content": f'Created the following subagent: {{"conversationId": "{rc}"}}'},
                    {"type": "GENERIC", "created_at": "2026-12-30T10:00:05Z", "tool_result": {"conversationId": rd}},
                ],
            )
            _write_ag_transcript(
                root,
                rb,
                [
                    {"type": "USER_INPUT", "created_at": "2026-12-30T11:00:00Z", "content": "Beta"},
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T11:00:01Z", "model": "gemini-4-helium", "input_tokens": 300, "cache_read_tokens": 700, "output_tokens": 100},
                    {"type": "GENERIC", "created_at": "2026-12-30T11:00:02Z", "result": {"conversationId": rc}},
                ],
            )
            _write_ag_transcript(
                root,
                rc,
                [
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:01:00Z", "model": "gemini-4-hydrogen", "input_tokens": 200, "cache_read_tokens": 800, "output_tokens": 50},
                    {"type": "GENERIC", "created_at": "2026-12-30T10:01:01Z", "content": f'Created the following subagent: {{"conversationId": "{ra}"}}'},
                ],
            )
            _write_jsonl(
                root / "c-main.jsonl",
                [
                    {"type": "user", "sessionId": "c-main", "timestamp": "2026-12-30T12:00:00Z", "message": {"content": [{"type": "text", "text": "Claude task"}]}},
                    {"type": "assistant", "sessionId": "c-main", "timestamp": "2026-12-30T12:00:05Z", "message": {"model": "claude-sonnet-5", "usage": {"input_tokens": 100, "cache_read_input_tokens": 400, "cache_creation_input_tokens": 50, "output_tokens": 25}}},
                ],
            )
            _write_jsonl(
                root / "c-main" / "subagents" / "c-sub.jsonl",
                [
                    {"type": "assistant", "sessionId": "c-main", "isSidechain": True, "timestamp": "2026-12-30T12:01:00Z", "message": {"model": "claude-haiku-5", "usage": {"input_tokens": 20, "cache_read_input_tokens": 80, "cache_creation_input_tokens": 10, "output_tokens": 5}}},
                ],
            )
            _write_jsonl(
                root / "cx.jsonl",
                [
                    {"type": "session_meta", "timestamp": "2026-12-30T13:00:00Z", "payload": {"id": "cx-1", "model": "gpt-5-codex"}},
                    {"type": "event_msg", "timestamp": "2026-12-30T13:00:01Z", "payload": {"type": "user_message", "message": "Codex task"}},
                    {"type": "event_msg", "timestamp": "2026-12-30T13:00:02Z", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 500, "cached_input_tokens": 400, "output_tokens": 50}}}},
                    {"type": "event_msg", "timestamp": "2026-12-29T13:00:02Z", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 999, "cached_input_tokens": 0, "output_tokens": 1}}}},
                ],
            )
            _write_jsonl(
                root / "cx-total.jsonl",
                [
                    {"type": "session_meta", "timestamp": "2026-12-30T14:00:00Z", "payload": {"id": "cx-2", "model": "o4-mini"}},
                    {"type": "token_count", "timestamp": "2026-12-30T14:00:05Z", "info": {"total_token_usage": {"input_tokens": 600, "cached_input_tokens": 500, "output_tokens": 40}}},
                ],
            )
            _write_jsonl(
                root / "pb-inline.jsonl",
                [
                    {"type": "meta", "session_id": "pb-1", "created_at_ms": 1798600000000},
                    {"type": "binding", "acp_session_id": ra},
                    {"type": "user", "timestamp": "2026-12-30T15:00:00Z", "text": "Pob inline"},
                    {"type": "usage", "timestamp": "2026-12-30T15:00:01Z", "model": "pob-1", "usage": {"prompt_tokens": 1000, "cached_tokens": 700, "cache_creation_tokens": 50, "completion_tokens": 100}},
                ],
            )
            _write_jsonl(
                root / "pb-bridge.jsonl",
                [
                    {"type": "meta", "session_id": "pb-2", "acp_session_id": "55555555-5555-5555-5555-555555555555"},
                    {"type": "user", "timestamp": "2026-12-30T15:05:00Z", "text": "Pob bridge"},
                ],
            )
            _write_jsonl(
                root / "pb-anthro.jsonl",
                [
                    {"type": "meta", "session_id": "pb-3"},
                    {"type": "turn", "timestamp": "2026-12-30T15:10:00Z", "input_tokens": 150, "cache_read_tokens": 350, "output_tokens": 30},
                ],
            )
            _write_jsonl(root / "empty.jsonl", ["bad json", ""])

            code, out, _ = self._call_main("--date", "2026-12-30", "--source", "auto", "--root", str(root), "--json")
            self.assertEqual(code, 0)
            data = json.loads(out)
            self.assertEqual(data["measurement_mode"], "estimated_only")
            self.assertTrue(len(data["cross_session_overlap"]) >= 1)
            self.assertTrue(len(data["warnings"]) >= 2)

            code_md, md_out, _ = self._call_main("--date", "2026-12-30", "--source", "auto", "--root", str(root), "--format", "markdown")
            self.assertEqual(code_md, 0)
            self.assertIn("Cross-session overlap", md_out)
            self.assertIn("Warnings:", md_out)
            self.assertIn("Alpha \\| Task", md_out)

            code_empty, empty_md, _ = self._call_main("--date", "2026-01-01", "--source", "auto", "--root", str(root), "--format", "markdown")
            self.assertEqual(code_empty, 0)
            self.assertIn("No active sessions", empty_md)

    def test_in_process_validation_errors_and_helpers(self) -> None:
        code, _, err = self._call_main("--date", "2026-02-30", "--format", "markdown")
        self.assertEqual(code, 1)
        self.assertIn("ERROR:", err)

        for args in (
            ("--tz-offset", "bad", "--json"),
            ("--tz-offset", "+14:30", "--json"),
            ("--date", "bad", "--json"),
            ("--top-models", "-1", "--json"),
            ("--low-cache-min-tokens", "-1", "--json"),
            ("--low-cache-min-hit-rate", "2.0", "--json"),
            ("--root", "", "--json"),
            ("--root", "a\x00b", "--json"),
        ):
            c, out, _ = self._call_main(*args)
            self.assertEqual(c, 1)
            self.assertFalse(json.loads(out)["ok"])

        # Default roots with non-existent fake HOME returns empty exact summary cleanly
        with tempfile.TemporaryDirectory() as fake_home:
            with mock.patch.dict(os.environ, {"HOME": fake_home}):
                c, out, _ = self._call_main("--source", "auto", "--json")
            self.assertEqual(c, 0)
            self.assertEqual(json.loads(out)["session_count"], 0)

        # Helper edge cases: numeric, timestamps, pure cycle
        m = self.mod
        self.assertEqual(m.safe_nonneg_int(True), 0)
        self.assertEqual(m.safe_nonneg_int(3.9), 3)
        self.assertEqual(m.safe_nonneg_int(-5), 0)
        self.assertEqual(m.safe_nonneg_int("42"), 42)
        self.assertEqual(m.safe_nonneg_int("bad"), 0)
        self.assertEqual(m.safe_nonneg_int([]), 0)
        self.assertTrue(m._is_invalid_numeric(True))
        self.assertTrue(m._is_invalid_numeric("xyz"))
        self.assertFalse(m._is_invalid_numeric("12"))
        self.assertTrue(m._is_invalid_numeric({}))

        tz_utc = m.parse_tz_offset("+00:00")[1]
        self.assertIsNone(m.parse_timestamp_date(None, tz_utc))
        self.assertIsNone(m.parse_timestamp_date(False, tz_utc))
        self.assertIsNone(m.parse_timestamp_date(-1, tz_utc))
        self.assertIsNone(m.parse_timestamp_date("", tz_utc))
        self.assertIsNone(m.parse_timestamp_date("not-a-ts", tz_utc))
        self.assertIsNotNone(m.parse_timestamp_date(1798600000, tz_utc))
        self.assertIsNotNone(m.parse_timestamp_date(1798600000000, tz_utc))
        self.assertIsNotNone(m.parse_timestamp_date(1798600000000000, tz_utc))
        self.assertIsNotNone(m.parse_timestamp_date(1798600000000000000, tz_utc))
        self.assertIsNotNone(m.parse_timestamp_date("2026-12-30T10:00:00", tz_utc))
        self.assertIsNone(m.parse_timestamp_date({}, tz_utc))
        self.assertEqual(m.redact_text(""), "")
        self.assertTrue(m.redact_text("x" * 200, 20).endswith("..."))

        # Pure cycle without USER_INPUT still emits deterministic root without crashing
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            a = "aaaaaaaa-0000-0000-0000-000000000001"
            b = "bbbbbbbb-0000-0000-0000-000000000002"
            _write_ag_transcript(
                root,
                a,
                [
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:00:00Z", "model": "m", "input_tokens": 100, "cache_read_tokens": 0, "output_tokens": 10},
                    {"type": "GENERIC", "created_at": "2026-12-30T10:00:01Z", "content": f'Created the following subagent: {{"conversationId": "{b}"}}'},
                ],
            )
            _write_ag_transcript(
                root,
                b,
                [
                    {"type": "PLANNER_RESPONSE", "created_at": "2026-12-30T10:00:02Z", "model": "m", "input_tokens": 50, "cache_read_tokens": 0, "output_tokens": 5},
                    {"type": "GENERIC", "created_at": "2026-12-30T10:00:03Z", "content": f'Created the following subagent: {{"conversationId": "{a}"}}'},
                ],
            )
            c, out, _ = self._call_main("--date", "2026-12-30", "--source", "antigravity", "--root", str(root), "--json")
            self.assertEqual(c, 0)
            cyc = json.loads(out)
            self.assertEqual(cyc["session_count"], 1)
            self.assertEqual(cyc["grand_totals"]["rollup_with_subagents"]["total_tokens"], 165)

        # Symlink default root skipped safely
        with tempfile.TemporaryDirectory() as tmp:
            tpath = Path(tmp)
            real = tpath / "real"
            real.mkdir()
            fake_home = tpath / "home"
            (fake_home / ".claude").mkdir(parents=True)
            os.symlink(real, fake_home / ".claude" / "projects")
            with mock.patch.dict(os.environ, {"HOME": str(fake_home)}):
                c, out, _ = self._call_main("--source", "claude", "--json")
            self.assertEqual(c, 0)
            self.assertTrue(any("symlink" in w.lower() for w in json.loads(out)["warnings"]))

    def test_redos_user_request_linear_time(self) -> None:
        m = self.mod
        payload = "<USER_REQUEST>" + (" " * 20_000) + "unclosed payload"
        t0 = time.perf_counter()
        result = m._extract_user_request(payload)
        elapsed = time.perf_counter() - t0
        self.assertLess(elapsed, 0.1, f"_extract_user_request took too long: {elapsed:.4f}s")
        self.assertEqual(result, payload)

        # Closed tag with surrounding whitespace extracts cleanly
        self.assertEqual(m._extract_user_request("pre <USER_REQUEST>  hello world  </USER_REQUEST> post"), "hello world")

    def test_ansi_control_bidi_stripping_and_url_credential_redaction(self) -> None:
        m = self.mod
        raw = (
            "\x1b[31mRed\x1b[0m\x00\x07\x85\u202eHidden\u2066RTL\u200f "
            "https://alice:" + "s3cr3tPass" + "@example.com/api "
            "postgres://dbuser:" + "dbP4ssword" + "@db.local:5432/prod "
            "mailto:ops:" + "mailPass99" + "@example.org"
        )
        clean = m.redact_text(raw, 400)
        self.assertNotIn("\x1b", clean)
        self.assertNotIn("\x00", clean)
        self.assertNotIn("\x07", clean)
        self.assertNotIn("\x85", clean)
        self.assertNotIn("\u202e", clean)
        self.assertNotIn("\u2066", clean)
        self.assertNotIn("\u200f", clean)
        self.assertNotIn("s3cr3tPass", clean)
        self.assertNotIn("dbP4ssword", clean)
        self.assertNotIn("mailPass99", clean)
        self.assertIn("https://alice:[REDACTED]@example.com/api", clean)
        self.assertIn("postgres://dbuser:[REDACTED]@db.local:5432/prod", clean)
        self.assertIn("mailto:ops:[REDACTED]@example.org", clean)

    def test_markdown_escaping_for_short_id_model_and_title(self) -> None:
        m = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            _write_jsonl(
                root / "hostile.jsonl",
                [
                    {
                        "type": "session_meta",
                        "timestamp": "2026-12-30T10:00:00Z",
                        "payload": {
                            "id": "id`|bad\x1b[31m\u202e123",
                            "model": "gpt`5|evil\x07",
                        },
                    },
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-30T10:00:01Z",
                        "payload": {"type": "user_message", "message": "title`|backtick"},
                    },
                    {
                        "type": "event_msg",
                        "timestamp": "2026-12-30T10:00:02Z",
                        "payload": {
                            "type": "token_count",
                            "info": {
                                "last_token_usage": {
                                    "input_tokens": 200,
                                    "cached_input_tokens": 100,
                                    "output_tokens": 20,
                                }
                            },
                        },
                    },
                ],
            )
            code, md, _ = self._call_main(
                "--date", "2026-12-30", "--source", "codex", "--root", str(root), "--format", "markdown"
            )
            self.assertEqual(code, 0)
            self.assertIn("title\\`\\|backtick", md)
            self.assertIn("id\\`\\|bad1", md)
            self.assertIn("gpt\\`5\\|evil", md)
            self.assertNotIn("\x1b", md)
            self.assertNotIn("\u202e", md)
            self.assertNotIn("\x07", md)

            # Direct render_markdown guard check even with pre-escaped/raw dict values
            fake_report = {
                "date": "2026-12-30",
                "tz_offset": "+00:00",
                "source": "codex",
                "measurement_mode": "exact",
                "session_count": 1,
                "grand_totals": {
                    "main_only": m.empty_bucket(),
                    "rollup_with_subagents": m.empty_bucket(),
                },
                "cross_session_overlap": [],
                "warnings": ["warn`|msg"],
                "sessions": [
                    {
                        "id": "a`b|c",
                        "short_id": "a`b|c",
                        "source": "codex",
                        "title": "t`1|2",
                        "subagent_count": 0,
                        "main": m.empty_bucket(),
                        "rollup": m.empty_bucket(),
                        "share_of_total_pct": 0.0,
                        "share_of_active_billable_pct": 0.0,
                        "top_models": [{"model": "m`1|2", "total_tokens": 1}],
                        "low_cache_warning": False,
                    }
                ],
            }
            rendered = m.render_markdown(fake_report)
            self.assertIn("`a\\`b\\|c`", rendered)
            self.assertIn("`m\\`1\\|2`", rendered)
            self.assertIn("t\\`1\\|2", rendered)
            self.assertIn("warn\\`\\|msg", rendered)

    def test_streaming_jsonl_and_nofollow_symlink_rejection(self) -> None:
        m = self.mod
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            target = root / "stream.jsonl"
            records = [
                {"type": "session_meta", "timestamp": "2026-12-30T10:00:00Z", "payload": {"id": "s1", "model": "gpt-5"}}
            ] + [
                {"type": "event_msg", "timestamp": "2026-12-30T10:00:01Z", "payload": {"type": "token_count", "info": {"last_token_usage": {"input_tokens": 10, "cached_input_tokens": 5, "output_tokens": 2}}}}
                for _ in range(150)
            ]
            _write_jsonl(target, records)

            # Peek detects format without reading the whole file
            has_rec, fmt = m._peek_format(target, limit=5)
            self.assertTrue(has_rec)
            self.assertEqual(fmt, "codex")

            # Stream yields records lazily as a generator
            stream = m.iter_jsonl_stream(target)
            self.assertTrue(hasattr(stream, "__next__"))
            first = next(stream)
            self.assertEqual(first["type"], "session_meta")
            rest_count = sum(1 for _ in stream)
            self.assertEqual(rest_count, 150)

            # O_NOFOLLOW rejects symlink target directly
            sym = root / "sym.jsonl"
            os.symlink(target, sym)
            if hasattr(os, "O_NOFOLLOW"):
                with self.assertRaises(OSError):
                    m._open_regular_file_nofollow(sym)

            # Opening a directory via _open_regular_file_nofollow fails S_ISREG check
            with self.assertRaises(OSError):
                m._open_regular_file_nofollow(root)


if __name__ == "__main__":
    unittest.main()
