"""Adversarial red-green unit tests for harness-guard-kit scripts, templates, and SKILL.md."""

from __future__ import annotations

import json
import os
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "core" / "skills" / "harness-guard-kit"
SKILL_MD = SKILL_DIR / "SKILL.md"
SUBAGENT_GUARD = SKILL_DIR / "scripts" / "subagent_guard.py"
CONTEXT_WATERMARK = SKILL_DIR / "scripts" / "context_watermark.py"
ANTIGRAVITY_TEMPLATE = SKILL_DIR / "templates" / "antigravity-hooks.json"
CLAUDE_TEMPLATE = SKILL_DIR / "templates" / "claude-code-hooks.json"


def _write_jsonl(path: Path, records: list[dict | str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    lines = [rec if isinstance(rec, str) else json.dumps(rec) for rec in records]
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def _run_hook(
    script: Path,
    stdin_text: str | None = None,
    args: list[str] | None = None,
    env_overrides: dict[str, str | None] | None = None,
) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    for key in (
        "AGY_SUBAGENT_MAX_TURNS",
        "AGY_SUBAGENT_MAX_PROMPT",
        "HARNESS_GUARD_MAX_TURNS",
        "HARNESS_GUARD_MAX_PROMPT",
        "AGY_WATERMARK_WARN",
        "AGY_WATERMARK_HIGH",
        "AGY_WATERMARK_RESET",
        "HARNESS_WATERMARK_WARN",
        "HARNESS_WATERMARK_HIGH",
        "HARNESS_WATERMARK_RESET",
    ):
        env.pop(key, None)
    if env_overrides:
        for k, v in env_overrides.items():
            if v is None:
                env.pop(k, None)
            else:
                env[k] = v
    cmd = [sys.executable, str(script)] + (args or [])
    return subprocess.run(
        cmd,
        input=stdin_text,
        capture_output=True,
        text=True,
        env=env,
        timeout=10,
        check=False,
    )


def _make_transcript(brain_root: Path, conv_id: str, records: list[dict | str]) -> Path:
    tpath = brain_root / conv_id / ".system_generated" / "logs" / "transcript.jsonl"
    _write_jsonl(tpath, records)
    return tpath


def _planner_with_tokens(input_tokens: int, cache_read_tokens: int = 0) -> dict:
    return {
        "type": "PLANNER_RESPONSE",
        "input_tokens": input_tokens,
        "cache_read_tokens": cache_read_tokens,
    }


class TestSkillMetadataAndHygiene(unittest.TestCase):
    def test_skill_md_frontmatter_and_line_budget(self) -> None:
        self.assertTrue(SKILL_MD.is_file(), f"missing {SKILL_MD}")
        text = SKILL_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 40, f"SKILL.md must be <= 40 lines, got {len(lines)}")
        self.assertEqual(lines[0].strip(), "---")
        match = re.search(r'^description:\s*"([^"]+)"\s*$', text, flags=re.MULTILINE)
        self.assertIsNotNone(match, "description must be double-quoted")
        desc = match.group(1)
        self.assertLessEqual(len(desc.encode("utf-8")), 180, "description must be <= 180 UTF-8 bytes")
        self.assertIsNone(re.search(r"[\u4e00-\u9fff]", text), "SKILL.md must be pure English")

    def test_scripts_executable_and_help_advertises_json(self) -> None:
        for script in (SUBAGENT_GUARD, CONTEXT_WATERMARK):
            self.assertTrue(script.is_file(), f"missing {script}")
            self.assertTrue(script.stat().st_mode & stat.S_IXUSR, f"{script.name} must be executable")
            proc = _run_hook(script, args=["--help"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("--json", proc.stdout)
            self.assertIn("--input", proc.stdout)

    def test_templates_valid_json_and_portable(self) -> None:
        for tpl in (ANTIGRAVITY_TEMPLATE, CLAUDE_TEMPLATE):
            self.assertTrue(tpl.is_file(), f"missing {tpl}")
            raw = tpl.read_text(encoding="utf-8")
            self.assertNotIn("/" + "Users" + "/", raw)
            self.assertNotIn("/" + "home" + "/", raw)
            data = json.loads(raw)
            self.assertIsInstance(data, dict)

        agy = json.loads(ANTIGRAVITY_TEMPLATE.read_text(encoding="utf-8"))
        self.assertIn("hooks", agy)
        self.assertIn("PreToolUse", agy["hooks"])
        self.assertIn("PreInvocation", agy["hooks"])
        agy_dump = json.dumps(agy)
        self.assertIn("subagent_guard.py", agy_dump)
        self.assertIn("context_watermark.py", agy_dump)

        claude = json.loads(CLAUDE_TEMPLATE.read_text(encoding="utf-8"))
        self.assertIn("hooks", claude)
        self.assertIn("PreToolUse", claude["hooks"])
        claude_dump = json.dumps(claude)
        self.assertIn("subagent_guard.py", claude_dump)
        self.assertIn("context_watermark.py", claude_dump)

    def test_zero_personal_paths_across_skill_dir(self) -> None:
        home_re = re.compile(r"/(" + "Users" + "|" + "home" + r")/[A-Za-z0-9._-]+")
        private_ip_re = re.compile(
            r"\b(?:192\.168|10\.\d{1,3}|172\.(?:1[6-9]|2\d|3[01])|100\.(?:6[4-9]|[7-9]\d|1[01]\d|12[0-7]))\.\d{1,3}\.\d{1,3}\b"
        )
        for p in sorted(SKILL_DIR.rglob("*")):
            if not p.is_file():
                continue
            if "__pycache__" in p.parts or p.suffix == ".pyc":
                continue
            txt = p.read_text(encoding="utf-8")
            self.assertIsNone(home_re.search(txt), f"home path leak in {p}")
            self.assertIsNone(private_ip_re.search(txt), f"private IP leak in {p}")
            self.assertNotIn("127.0.0.1", txt, f"loopback literal in {p}")


class TestSubagentGuard(unittest.TestCase):
    def _spawn_caller(
        self,
        brain_root: Path,
        caller_id: str,
        recipient_id: str,
        type_name: str = "dev-core",
    ) -> Path:
        return _make_transcript(
            brain_root,
            caller_id,
            [
                {
                    "type": "PLANNER_RESPONSE",
                    "tool_calls": [
                        {"name": "invoke_subagent", "args": {"TypeName": type_name}},
                    ],
                },
                {
                    "type": "GENERIC",
                    "content": f'Created the following subagent: {{"conversationId": "{recipient_id}"}}',
                },
            ],
        )

    def test_allows_below_thresholds_and_denies_at_turn_limit(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            caller = self._spawn_caller(brain, "caller-1", "child-1")
            _make_transcript(brain, "child-1", [_planner_with_tokens(1000, 500) for _ in range(34)])
            payload = {
                "transcriptPath": str(caller),
                "toolCall": {"args": {"Recipient": "child-1", "Message": "continue"}},
            }
            proc = _run_hook(SUBAGENT_GUARD, stdin_text=json.dumps(payload))
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            _make_transcript(brain, "child-1", [_planner_with_tokens(1000, 500) for _ in range(35)])
            proc = _run_hook(SUBAGENT_GUARD, stdin_text=json.dumps(payload))
            self.assertEqual(proc.returncode, 0)
            verdict = json.loads(proc.stdout)
            self.assertEqual(verdict["decision"], "deny")
            self.assertIn("invoke_subagent", verdict["reason"])
            self.assertIn("[FORCE_REUSE]", verdict["reason"])

    def test_denies_at_prompt_limit_and_honors_env_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            caller = self._spawn_caller(brain, "caller-1", "child-prompt")
            _make_transcript(brain, "child-prompt", [_planner_with_tokens(100_000, 80_000)])
            payload = {
                "transcriptPath": str(caller),
                "toolCall": {"args": {"Recipient": "child-prompt", "Message": "next"}},
            }
            proc = _run_hook(SUBAGENT_GUARD, stdin_text=json.dumps(payload))
            self.assertEqual(json.loads(proc.stdout)["decision"], "deny")

            # Raised via primary AGY env var -> allow
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(payload),
                env_overrides={"AGY_SUBAGENT_MAX_PROMPT": "250000"},
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Lowered via generic HARNESS fallback env var -> deny
            _make_transcript(brain, "child-prompt", [_planner_with_tokens(5000, 0), _planner_with_tokens(5000, 0)])
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(payload),
                env_overrides={"HARNESS_GUARD_MAX_TURNS": "2"},
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "deny")

            # Invalid / non-positive env values fall back to defaults -> allow
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(payload),
                env_overrides={"AGY_SUBAGENT_MAX_TURNS": "not-a-number", "AGY_SUBAGENT_MAX_PROMPT": "-5"},
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Zero env value falls back to default -> allow
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(payload),
                env_overrides={"AGY_SUBAGENT_MAX_TURNS": "0"},
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

    def test_exemptions_force_reuse_browser_quoted_and_non_spawned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            # Browser subagent with JSON-quoted TypeName
            caller_b = self._spawn_caller(brain, "caller-b", "child-browser", type_name='"browser"')
            _make_transcript(brain, "child-browser", [_planner_with_tokens(250_000, 0) for _ in range(40)])
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(caller_b),
                        "toolCall": {"args": {"Recipient": "child-browser", "Message": "click"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # [FORCE_REUSE] exemption
            caller_f = self._spawn_caller(brain, "caller-f", "child-heavy", type_name="dev-core")
            _make_transcript(brain, "child-heavy", [_planner_with_tokens(250_000, 0)])
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(caller_f),
                        "toolCall": {"args": {"Recipient": "child-heavy", "Message": "[FORCE_REUSE] patch line 10"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Non-spawned / child-to-parent exemption
            child_sender = _make_transcript(brain, "child-sender", [_planner_with_tokens(500, 0)])
            _make_transcript(brain, "parent-target", [_planner_with_tokens(300_000, 0) for _ in range(50)])
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(child_sender),
                        "toolCall": {"args": {"Recipient": "parent-target", "Message": "done"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

    def test_multi_spawn_matching_strategies(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            # 1-to-1 alignment with interleaved non-spawn tool call
            caller_1to1 = _make_transcript(
                brain,
                "caller-1to1",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "read_file", "args": {"Path": "x"}},
                            {"name": "invoke_subagent", "args": {"TypeName": "browser"}},
                            {"name": "invoke_subagent", "args": {"TypeName": "qa-core"}},
                        ],
                    },
                    {"type": "GENERIC", "content": "file content"},
                    {"type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "c-br"}'},
                    {"type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "c-qa"}'},
                ],
            )
            _make_transcript(brain, "c-br", [_planner_with_tokens(250_000, 0)])
            _make_transcript(brain, "c-qa", [_planner_with_tokens(250_000, 0)])
            r_br = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {"transcriptPath": str(caller_1to1), "toolCall": {"args": {"Recipient": "c-br", "Message": "hi"}}}
                ),
            )
            r_qa = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {"transcriptPath": str(caller_1to1), "toolCall": {"args": {"Recipient": "c-qa", "Message": "hi"}}}
                ),
            )
            self.assertEqual(json.loads(r_br.stdout)["decision"], "allow")
            self.assertEqual(json.loads(r_qa.stdout)["decision"], "deny")

            # Sequential fallback when GENERIC count != tool_calls count
            caller_seq = _make_transcript(
                brain,
                "caller-seq",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [
                            {"name": "invoke_subagent", "args": {"TypeName": "browser"}},
                            {"name": "invoke_subagent", "args": {"TypeName": "dev-a"}},
                        ],
                    },
                    {"type": "GENERIC", "content": "extra noise"},
                    {"type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "s-br"}'},
                    {"type": "GENERIC", "content": 'Created the following subagent: {"conversationId": "s-dev"}'},
                    {"type": "PLANNER_RESPONSE", "tool_calls": []},
                ],
            )
            _make_transcript(brain, "s-br", [_planner_with_tokens(250_000, 0)])
            _make_transcript(brain, "s-dev", [_planner_with_tokens(250_000, 0)])
            r_seq_br = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {"transcriptPath": str(caller_seq), "toolCall": {"args": {"Recipient": "s-br", "Message": "hi"}}}
                ),
            )
            r_seq_dev = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {"transcriptPath": str(caller_seq), "toolCall": {"args": {"Recipient": "s-dev", "Message": "hi"}}}
                ),
            )
            self.assertEqual(json.loads(r_seq_br.stdout)["decision"], "allow")
            self.assertEqual(json.loads(r_seq_dev.stdout)["decision"], "deny")

            # Single-spawn fallback without "Created the following subagent:" prefix
            caller_single = _make_transcript(
                brain,
                "caller-single",
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": "dev-b"}}],
                    },
                    {"type": "GENERIC", "content": 'ok {"conversationId": "single-1"}'},
                    {"type": "GENERIC", "content": "follow-up"},
                ],
            )
            _make_transcript(brain, "single-1", [_planner_with_tokens(250_000, 0)])
            r_single = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(caller_single),
                        "toolCall": {"args": {"Recipient": "single-1", "Message": "hi"}},
                    }
                ),
            )
            self.assertEqual(json.loads(r_single.stdout)["decision"], "deny")

    def test_security_unsafe_recipients_symlinks_and_fail_open(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            caller = self._spawn_caller(brain, "caller-sec", "real-child")
            real_target = _make_transcript(brain, "real-child", [_planner_with_tokens(300_000, 0)])

            # Unsafe recipient IDs (including ".", "..", ANSI escape, BiDi, whitespace padding)
            for bad_id in (
                "",
                ".",
                "..",
                "../escape",
                "a..b",
                "a/b",
                "a\\b",
                "bad\x00id",
                " padded",
                "padded ",
                "id\x1b[31m",
                "id\u202eabc",
            ):
                proc = _run_hook(
                    SUBAGENT_GUARD,
                    stdin_text=json.dumps(
                        {
                            "transcriptPath": str(caller),
                            "toolCall": {"args": {"Recipient": bad_id, "Message": "x"}},
                        }
                    ),
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Null byte in transcriptPath fails open
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": f"{caller}\x00bad",
                        "toolCall": {"args": {"Recipient": "real-child", "Message": "x"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Symlinked recipient directory in brain root rejected
            sym_dir_caller = self._spawn_caller(brain, "caller-symdir", "symdir-child")
            (brain / "symdir-child").symlink_to(brain / "real-child")
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(sym_dir_caller),
                        "toolCall": {"args": {"Recipient": "symdir-child", "Message": "x"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Oversized stdin fails open with allow
            oversized = json.dumps(
                {
                    "transcriptPath": str(caller),
                    "toolCall": {"args": {"Recipient": "real-child", "Message": "A" * 1_100_000}},
                }
            )
            proc = _run_hook(SUBAGENT_GUARD, stdin_text=oversized)
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Symlink target transcript rejected (fail-open allow)
            link_caller = self._spawn_caller(brain, "caller-sym", "sym-child")
            sym_path = brain / "sym-child" / ".system_generated" / "logs" / "transcript.jsonl"
            sym_path.parent.mkdir(parents=True, exist_ok=True)
            sym_path.symlink_to(real_target)
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(link_caller),
                        "toolCall": {"args": {"Recipient": "sym-child", "Message": "x"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Symlink caller transcript rejected
            sym_caller = Path(tmp) / "caller_link.jsonl"
            sym_caller.symlink_to(caller)
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(sym_caller),
                        "toolCall": {"args": {"Recipient": "real-child", "Message": "x"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Malformed inputs / missing fields fail-open
            for bad_raw in ("", "   ", "{bad json", "[]", "{}", '{"toolCall": "bad"}', '{"toolCall": {"args": []}}'):
                proc = _run_hook(SUBAGENT_GUARD, stdin_text=bad_raw)
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

    def test_cli_json_and_input_file_modes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            caller = self._spawn_caller(brain, "caller-cli", "child-cli")
            _make_transcript(brain, "child-cli", [_planner_with_tokens(200_000, 0)])
            payload_file = Path(tmp) / "payload.json"
            payload_file.write_text(
                json.dumps(
                    {
                        "transcriptPath": str(caller),
                        "toolCall": {"args": {"Recipient": "child-cli", "Message": "go"}},
                    }
                ),
                encoding="utf-8",
            )
            proc = _run_hook(SUBAGENT_GUARD, args=["--input", str(payload_file), "--json"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["decision"], "deny")

            # Symlink --input file fails open safely
            sym_input = Path(tmp) / "payload_link.json"
            sym_input.symlink_to(payload_file)
            proc = _run_hook(SUBAGENT_GUARD, args=["--input", str(sym_input), "--json"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

            # Missing --input file fails open safely
            proc = _run_hook(SUBAGENT_GUARD, args=["--input", str(Path(tmp) / "missing.json"), "--json"])
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout)["decision"], "allow")

    def test_ignores_malformed_transcript_lines_and_handles_quoted_escape(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            brain = Path(tmp) / "brain"
            caller = _make_transcript(
                brain,
                "caller-noise",
                [
                    "",
                    "{not json",
                    "[]",
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": '"\\bad"'}}],
                    },
                    {
                        "type": "GENERIC",
                        "content": 'Created the following subagent: {"conversationId": "noisy-child"}',
                    },
                ],
            )
            _make_transcript(
                brain,
                "noisy-child",
                [
                    "{broken",
                    "[]",
                    {"type": "PLANNER_RESPONSE"},
                    {"type": "PLANNER_RESPONSE", "input_tokens": "invalid", "cache_read_tokens": 0},
                    _planner_with_tokens(190_000, 0),
                ],
            )
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(caller),
                        "toolCall": {"args": {"Recipient": "noisy-child", "Message": "go"}},
                    }
                ),
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "deny")

    def test_brain_root_fallback_when_non_standard_suffix(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            brain = fake_home / ".gemini" / "antigravity" / "brain"
            caller = Path(tmp) / "custom_caller.jsonl"
            _write_jsonl(
                caller,
                [
                    {
                        "type": "PLANNER_RESPONSE",
                        "tool_calls": [{"name": "invoke_subagent", "args": {"TypeName": "dev-x"}}],
                    },
                    {
                        "type": "GENERIC",
                        "content": 'Created the following subagent: {"conversationId": "fb-child"}',
                    },
                ],
            )
            _make_transcript(brain, "fb-child", [_planner_with_tokens(200_000, 0)])
            proc = _run_hook(
                SUBAGENT_GUARD,
                stdin_text=json.dumps(
                    {
                        "transcriptPath": str(caller),
                        "toolCall": {"args": {"Recipient": "fb-child", "Message": "hi"}},
                    }
                ),
                env_overrides={"HOME": str(fake_home)},
            )
            self.assertEqual(json.loads(proc.stdout)["decision"], "deny")


class TestContextWatermark(unittest.TestCase):
    def _payload(
        self,
        transcript: Path,
        artifact_dir: Path,
        conv_id: str = "conv-1",
        invocation_num: int = 0,
    ) -> dict:
        return {
            "invocationNum": invocation_num,
            "conversationId": conv_id,
            "transcriptPath": str(transcript),
            "artifactDirectoryPath": str(artifact_dir),
        }

    def test_fast_path_invocation_nonzero_zero_io(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            missing_t = Path(tmp) / "does_not_exist.jsonl"
            artifact = Path(tmp) / "art"
            proc = _run_hook(
                CONTEXT_WATERMARK,
                stdin_text=json.dumps(self._payload(missing_t, artifact, invocation_num=1)),
            )
            self.assertEqual(proc.returncode, 0)
            self.assertEqual(json.loads(proc.stdout), {})
            self.assertFalse((artifact / "scratch").exists())

    def test_thresholds_debounce_escalation_and_compaction_reset(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "transcript.jsonl"
            artifact = Path(tmp) / "artifact"

            # Below warn -> {}
            _write_jsonl(transcript, [_planner_with_tokens(150_000, 50_000)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            self.assertEqual(json.loads(r.stdout), {})

            # Warn -> injectSteps notice
            _write_jsonl(transcript, [_planner_with_tokens(180_000, 50_000)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            out = json.loads(r.stdout)
            self.assertIn("injectSteps", out)
            msg = out["injectSteps"][0]["systemMessage"]["systemMessage"]
            self.assertIn("~230K tokens", msg)
            self.assertIn("/compact", msg)

            # Same warn bucket -> debounced {}
            _write_jsonl(transcript, [_planner_with_tokens(200_000, 60_000)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            self.assertEqual(json.loads(r.stdout), {})

            # Escalate warn -> high -> injectSteps notice
            _write_jsonl(transcript, [_planner_with_tokens(200_000, 160_000)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            out_hi = json.loads(r.stdout)
            self.assertIn("injectSteps", out_hi)
            self.assertIn("~360K tokens", out_hi["injectSteps"][0]["systemMessage"]["systemMessage"])

            # Same high bucket -> debounced {}
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            self.assertEqual(json.loads(r.stdout), {})

            # Drop to warn while recorded high -> no downgrade alert
            _write_jsonl(transcript, [_planner_with_tokens(225_000, 0)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            self.assertEqual(json.loads(r.stdout), {})

            # Compaction drop below reset (120K) -> clears stored state
            _write_jsonl(transcript, [_planner_with_tokens(80_000, 0)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            self.assertEqual(json.loads(r.stdout), {})
            state_file = artifact / "scratch" / ".context_watermark_state.json"
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")), {})

            # Warn triggers again after reset
            _write_jsonl(transcript, [_planner_with_tokens(220_000, 0)])
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            self.assertIn("injectSteps", json.loads(r.stdout))

    def test_env_overrides_and_reset_cap(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "transcript.jsonl"
            artifact = Path(tmp) / "artifact"
            _write_jsonl(transcript, [_planner_with_tokens(100_000, 0)])
            envs = {
                "HARNESS_WATERMARK_WARN": "90000",
                "HARNESS_WATERMARK_HIGH": "150000",
                "HARNESS_WATERMARK_RESET": "200000",
            }
            r = _run_hook(
                CONTEXT_WATERMARK,
                stdin_text=json.dumps(self._payload(transcript, artifact)),
                env_overrides=envs,
            )
            self.assertIn("injectSteps", json.loads(r.stdout))

            # Reset is capped at warn (90K), so 95K does not reset stored state
            _write_jsonl(transcript, [_planner_with_tokens(95_000, 0)])
            r = _run_hook(
                CONTEXT_WATERMARK,
                stdin_text=json.dumps(self._payload(transcript, artifact)),
                env_overrides=envs,
            )
            self.assertEqual(json.loads(r.stdout), {})
            state_file = artifact / "scratch" / ".context_watermark_state.json"
            self.assertEqual(json.loads(state_file.read_text(encoding="utf-8")).get("conv-1"), "warn")

            # Invalid env falls back to default (220K warn)
            r = _run_hook(
                CONTEXT_WATERMARK,
                stdin_text=json.dumps(self._payload(transcript, artifact, conv_id="conv-2")),
                env_overrides={"AGY_WATERMARK_WARN": "bad", "AGY_WATERMARK_HIGH": "0"},
            )
            self.assertEqual(json.loads(r.stdout), {})

    def test_tail_truncation_skips_partial_first_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            transcript = Path(tmp) / "large.jsonl"
            artifact = Path(tmp) / "artifact"
            filler = json.dumps({"type": "GENERIC", "content": "x" * 2000})
            lines = [json.dumps(_planner_with_tokens(500_000, 0))] + [filler] * 45 + [
                json.dumps(_planner_with_tokens(240_000, 0)),
                "{broken",
                json.dumps({"type": "PLANNER_RESPONSE"}),
                json.dumps({"type": "PLANNER_RESPONSE", "input_tokens": "bad"}),
            ]
            transcript.write_text("\n".join(lines) + "\n", encoding="utf-8")
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(transcript, artifact)))
            out = json.loads(r.stdout)
            self.assertIn("~240K tokens", out["injectSteps"][0]["systemMessage"]["systemMessage"])

    def test_symlink_and_corrupt_state_safety(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            real_t = Path(tmp) / "real.jsonl"
            _write_jsonl(real_t, [_planner_with_tokens(260_000, 0)])
            artifact = Path(tmp) / "artifact"

            # Symlink transcript rejected
            sym_t = Path(tmp) / "sym.jsonl"
            sym_t.symlink_to(real_t)
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(sym_t, artifact)))
            self.assertEqual(json.loads(r.stdout), {})

            # Symlink state file rejected (must not overwrite target)
            victim = Path(tmp) / "victim.txt"
            victim.write_text("keep-me", encoding="utf-8")
            scratch = artifact / "scratch"
            scratch.mkdir(parents=True, exist_ok=True)
            state_file = scratch / ".context_watermark_state.json"
            state_file.symlink_to(victim)
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, artifact)))
            self.assertEqual(json.loads(r.stdout), {})
            self.assertEqual(victim.read_text(encoding="utf-8"), "keep-me")

            # Symlinked artifactDirectoryPath rejected (zero scratch/ or state file created in target)
            target_dir = Path(tmp) / "real_target_dir"
            target_dir.mkdir()
            link_art = Path(tmp) / "link_artifact"
            link_art.symlink_to(target_dir)
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, link_art)))
            self.assertEqual(r.returncode, 0)
            self.assertEqual(json.loads(r.stdout), {})
            self.assertFalse((target_dir / "scratch").exists())
            self.assertFalse((target_dir / "scratch" / ".context_watermark_state.json").exists())

            # Symlinked intermediate ancestor below artifactDirectoryPath rejected
            nested_art = link_art / "nested" / "sub"
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, nested_art)))
            self.assertEqual(r.returncode, 0)
            self.assertEqual(json.loads(r.stdout), {})
            self.assertFalse((target_dir / "nested").exists())

            # Relative symlink artifactDirectoryPath rejected (both direct and nested)
            victim = Path(tmp) / "rel_victim"
            (victim / "scratch").mkdir(parents=True)
            rel_link = Path(tmp) / "rel_link"
            rel_link.symlink_to(victim)
            for rel_arg in ("rel_link", "rel_link/nested"):
                proc = subprocess.run(
                    [sys.executable, str(CONTEXT_WATERMARK)],
                    input=json.dumps(
                        {
                            "invocationNum": 0,
                            "conversationId": "conv-rel",
                            "transcriptPath": str(real_t),
                            "artifactDirectoryPath": rel_arg,
                        }
                    ),
                    cwd=tmp,
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(proc.returncode, 0)
                self.assertEqual(json.loads(proc.stdout), {})
            self.assertFalse((victim / "scratch" / ".context_watermark_state.json").exists())
            self.assertFalse((victim / "nested").exists())

            # Relative non-symlink artifactDirectoryPath works cleanly
            proc = subprocess.run(
                [sys.executable, str(CONTEXT_WATERMARK)],
                input=json.dumps(
                    {
                        "invocationNum": 0,
                        "conversationId": "conv-rel-ok",
                        "transcriptPath": str(real_t),
                        "artifactDirectoryPath": "rel_clean/sub",
                    }
                ),
                cwd=tmp,
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 0)
            self.assertIn("injectSteps", json.loads(proc.stdout))

            # Nonexistent dir under /tmp works while symlinked target directly inside /tmp fails safe
            tmp_base = Path("/tmp")
            if tmp_base.is_dir():
                clean_tmp_art = tmp_base / f"hg_clean_{os.getpid()}"
                link_tmp_art = tmp_base / f"hg_link_{os.getpid()}"
                import shutil

                try:
                    if clean_tmp_art.exists() or clean_tmp_art.is_symlink():
                        shutil.rmtree(clean_tmp_art, ignore_errors=True)
                    if link_tmp_art.exists() or link_tmp_art.is_symlink():
                        link_tmp_art.unlink()
                    r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, clean_tmp_art, conv_id="c_tmp")))
                    self.assertEqual(r.returncode, 0)
                    self.assertIn("injectSteps", json.loads(r.stdout))

                    link_tmp_art.symlink_to(target_dir)
                    r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, link_tmp_art, conv_id="c_tmplink")))
                    self.assertEqual(r.returncode, 0)
                    self.assertEqual(json.loads(r.stdout), {})
                    self.assertFalse((target_dir / "scratch").exists())
                finally:
                    if link_tmp_art.is_symlink():
                        link_tmp_art.unlink()
                    if clean_tmp_art.exists() and not clean_tmp_art.is_symlink():
                        shutil.rmtree(clean_tmp_art, ignore_errors=True)

            # Symlink scratch dir rejected
            art2 = Path(tmp) / "artifact2"
            art2.mkdir()
            (art2 / "scratch").symlink_to(Path(tmp))
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, art2)))
            self.assertEqual(json.loads(r.stdout), {})

            # Oversized state file ignored (not overwritten)
            oversized_state = state_file.parent / ".context_watermark_state.json"
            oversized_state.unlink()
            oversized_state.write_text('{"x": "' + ("a" * 70_000) + '"}', encoding="utf-8")
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, artifact, conv_id="c_big")))
            self.assertEqual(json.loads(r.stdout), {})
            self.assertGreater(oversized_state.stat().st_size, 65_536)

            # Corrupt state file recovers cleanly
            state_file.unlink()
            state_file.write_text("{corrupt", encoding="utf-8")
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, artifact)))
            self.assertIn("injectSteps", json.loads(r.stdout))

            # Non-dict JSON state file recovers cleanly
            state_file.write_text("[1,2,3]", encoding="utf-8")
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(self._payload(real_t, artifact, conv_id="c2")))
            self.assertIn("injectSteps", json.loads(r.stdout))

    def test_fail_open_invalid_payloads_and_cli_input(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            for bad in (
                "",
                "  ",
                "{bad",
                "[]",
                json.dumps({"invocationNum": 0}),
                json.dumps({"invocationNum": 0, "conversationId": "c", "transcriptPath": ""}),
                json.dumps({"invocationNum": 0, "conversationId": "c", "transcriptPath": "/no/such", "artifactDirectoryPath": ""}),
                json.dumps({"invocationNum": 0, "conversationId": "c", "transcriptPath": "/no/such", "artifactDirectoryPath": tmp}),
                json.dumps({"invocationNum": False, "conversationId": "c", "transcriptPath": "/no/such", "artifactDirectoryPath": tmp}),
                json.dumps({"invocationNum": 0, "conversationId": "c", "transcriptPath": "/no/such", "artifactDirectoryPath": f"{tmp}/../escape"}),
            ):
                r = _run_hook(CONTEXT_WATERMARK, stdin_text=bad)
                self.assertEqual(r.returncode, 0)
                self.assertEqual(json.loads(r.stdout), {})

            # Boolean invocationNum: false ignored even with valid high-token transcript
            transcript = Path(tmp) / "t.jsonl"
            artifact = Path(tmp) / "art"
            _write_jsonl(transcript, [_planner_with_tokens(250_000, 0)])
            bool_payload = self._payload(transcript, artifact)
            bool_payload["invocationNum"] = False
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=json.dumps(bool_payload))
            self.assertEqual(r.returncode, 0)
            self.assertEqual(json.loads(r.stdout), {})
            self.assertFalse((artifact / "scratch").exists())

            # Oversized stdin fails open with {}
            oversized = json.dumps(
                {
                    "invocationNum": 0,
                    "conversationId": "c" * 1_100_000,
                    "transcriptPath": str(transcript),
                    "artifactDirectoryPath": str(artifact),
                }
            )
            r = _run_hook(CONTEXT_WATERMARK, stdin_text=oversized)
            self.assertEqual(r.returncode, 0)
            self.assertEqual(json.loads(r.stdout), {})

            # --input file mode with --json
            pfile = Path(tmp) / "in.json"
            pfile.write_text(json.dumps(self._payload(transcript, artifact)), encoding="utf-8")
            r = _run_hook(CONTEXT_WATERMARK, args=["--input", str(pfile), "--json"])
            self.assertEqual(r.returncode, 0)
            self.assertIn("injectSteps", json.loads(r.stdout))

            # Missing & symlink --input fail open
            sym_in = Path(tmp) / "in_link.json"
            sym_in.symlink_to(pfile)
            for target in (sym_in, Path(tmp) / "missing.json"):
                r = _run_hook(CONTEXT_WATERMARK, args=["--input", str(target), "--json"])
                self.assertEqual(r.returncode, 0)
                self.assertEqual(json.loads(r.stdout), {})


if __name__ == "__main__":
    unittest.main()
