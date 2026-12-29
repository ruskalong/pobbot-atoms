"""Unit and adversarial tests for jsonl-session-forensics (inspect_jsonl_session.py)."""

from __future__ import annotations

import json
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPT_PATH = (
    REPO_ROOT
    / "core"
    / "skills"
    / "jsonl-session-forensics"
    / "scripts"
    / "inspect_jsonl_session.py"
)


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _fake_sk() -> str:
    return "sk-" + "live-" + "AbCdEf1234567890"


def _fake_ghp() -> str:
    return "ghp" + "_" + "1234567890abcdef1234"


def _fake_aws() -> str:
    return "AKIA" + "IOSFODNN7EXAMPLE"


def _fake_slack() -> str:
    return "xoxb" + "-" + "1234567890-abcdef"


def _fake_pem() -> str:
    hdr = "-----" + "BEGIN " + "RSA PRIVATE KEY" + "-----"
    ftr = "-----" + "END " + "RSA PRIVATE KEY" + "-----"
    return f"{hdr} MIIEFAKEKEYBODY {ftr}"


def _write_lines(path: Path, lines: list[str]) -> Path:
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return path


class TestJsonlSessionForensics(unittest.TestCase):
    def test_executable_and_help_advertises_json_and_subcommands(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"missing script: {SCRIPT_PATH}")
        self.assertTrue(SCRIPT_PATH.stat().st_mode & stat.S_IXUSR, "script must be executable")
        proc = _run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--json", proc.stdout)
        for cmd in ("summary", "timeline", "anomalies", "correlate"):
            self.assertIn(cmd, proc.stdout)

    def test_summary_mixed_timestamps_malformed_oversized_and_tail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "session.jsonl"
            big_text = "x" * 70000
            _write_lines(
                log,
                [
                    json.dumps({"seq": 1, "role": "user", "ts_ms": 1798552000000, "text": "hello"}),
                    "",
                    json.dumps({"seq": 2, "type": "assistant", "timestamp": "2026-12-29T13:46:45Z", "content": "hi"}),
                    "not valid json",
                    json.dumps({"seq": 5, "kind": "error", "time": 1798552010, "err": "boom"}),
                    json.dumps({"seq": 4, "role": "human", "created_at": "2026-12-29T21:47:00+08:00", "message": big_text}),
                    '{"seq": 6, "role": "assistant", "text": "trunc',
                ],
            )
            proc = _run_cli("summary", str(log), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["status"], "pass")
            self.assertEqual(data["command"], "summary")
            self.assertEqual(data["total_lines"], 7)
            self.assertEqual(data["blank_lines"], 1)
            self.assertEqual(data["non_empty_lines"], 6)
            self.assertEqual(data["parsed_records"], 4)
            self.assertEqual(data["malformed_line_count"], 2)
            self.assertEqual(data["malformed_lines"], [4, 7])
            self.assertFalse(data["malformed_details"][0]["truncated_tail"])
            self.assertTrue(data["malformed_details"][1]["truncated_tail"])
            self.assertEqual(data["role_counts"], {"assistant": 1, "error": 1, "user": 2})
            self.assertEqual(data["seq_range"], {"min": 1, "max": 5, "count": 4})
            self.assertEqual(data["seq_gap_count"], 1)
            self.assertEqual(data["seq_regression_count"], 1)
            self.assertTrue(data["unanswered_tail"])
            self.assertEqual(data["error_count"], 1)
            self.assertEqual(data["oversized_line_count"], 1)
            self.assertEqual(data["oversized_lines"][0]["line"], 6)
            self.assertGreater(data["oversized_lines"][0]["bytes"], 65536)
            self.assertEqual(data["start_ts"], "2026-12-29T13:46:40Z")
            self.assertEqual(data["end_ts"], "2026-12-29T13:47:00Z")
            self.assertEqual(data["duration_s"], 20.0)
            self.assertEqual(data["last_user"]["line"], 6)
            self.assertEqual(data["last_assistant"]["line"], 3)

    def test_timeline_filter_tail_delta_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "timeline.jsonl"
            sk = _fake_sk()
            ghp = _fake_ghp()
            _write_lines(
                log,
                [
                    json.dumps({"seq": 1, "role": "system", "ts": "2026-12-29T10:00:00Z", "text": "boot"}),
                    json.dumps(
                        {
                            "seq": 2,
                            "role": "user",
                            "ts": "2026-12-29T10:00:05Z",
                            "content": f"use Authorization: Bearer supersecret999 and {sk}",
                        }
                    ),
                    json.dumps(
                        {
                            "seq": 3,
                            "type": "message",
                            "ts": "2026-12-29T10:00:12.500Z",
                            "message": {
                                "role": "assistant",
                                "content": [
                                    {"type": "text", "text": f"token {ghp} handled"},
                                    {"type": "tool_use", "id": "call_99", "name": "lookup"},
                                ],
                            },
                        }
                    ),
                    json.dumps(
                        {
                            "seq": 4,
                            "role": "tool_result",
                            "ts": "2026-12-29T10:00:14Z",
                            "tool_call_id": "call_99",
                            "content": "done",
                        }
                    ),
                    json.dumps(
                        {
                            "seq": 5,
                            "kind": "error",
                            "ts": "2026-12-29T10:00:20Z",
                            "error": "upstream timeout " + "x" * 100,
                        }
                    ),
                ],
            )
            proc = _run_cli(
                "timeline",
                str(log),
                "--types",
                "user,assistant,error",
                "--tail",
                "3",
                "--max-chars",
                "60",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["matched_records"], 3)
            self.assertEqual(data["returned_count"], 3)
            entries = data["entries"]
            self.assertEqual([e["line"] for e in entries], [2, 3, 5])
            self.assertIsNone(entries[0]["delta_s"])
            self.assertEqual(entries[1]["delta_s"], 7.5)
            self.assertEqual(entries[2]["delta_s"], 7.5)
            self.assertEqual(entries[1]["call_id"], "call_99")
            self.assertTrue(entries[2]["is_error"])
            self.assertLessEqual(len(entries[2]["preview"]), 60)
            self.assertTrue(entries[2]["preview"].endswith("..."))
            raw_out = proc.stdout
            self.assertNotIn(sk, raw_out)
            self.assertNotIn(ghp, raw_out)
            self.assertNotIn("supersecret999", raw_out)
            self.assertIn("[REDACTED", raw_out)

    def test_anomalies_detects_all_failure_classes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            log = Path(tmp) / "anomalies.jsonl"
            _write_lines(
                log,
                [
                    json.dumps({"seq": 1, "role": "user", "ts": "2026-12-29T12:00:00Z", "text": "first"}),
                    json.dumps({"seq": 4, "role": "assistant", "ts": "2026-12-29T12:02:00Z", "text": "slow reply"}),
                    json.dumps({"seq": 3, "type": "tool_call", "call_id": "c_matched", "name": "read", "ts": "2026-12-29T12:02:01Z"}),
                    json.dumps({"seq": 3, "type": "tool_result", "tool_call_id": "c_matched", "content": "ok", "ts": "2026-12-29T12:02:02Z"}),
                    json.dumps({"seq": 4, "type": "tool_use", "call_id": "c_orphan", "name": "exec", "ts": "2026-12-29T12:02:03Z"}),
                    "corrupt-middle-line",
                    json.dumps({"seq": 5, "kind": "error", "err": "socket closed", "ts": "2026-12-29T12:02:05Z"}),
                    json.dumps({"seq": 6, "role": "user", "text": "still waiting?", "ts": "2026-12-29T12:02:10Z"}),
                    '{"seq": 7, "role": "assistant", "text": "cut off',
                ],
            )
            proc = _run_cli("anomalies", str(log), "--stale-sec", "60", "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertTrue(data["has_anomalies"])
            counts = data["counts_by_kind"]
            self.assertEqual(counts["unanswered_user_tail"], 1)
            self.assertEqual(counts["malformed_json_line"], 1)
            self.assertEqual(counts["truncated_tail"], 1)
            self.assertEqual(counts["seq_gap"], 1)
            self.assertEqual(counts["seq_regression"], 2)  # 4->3 (decrease) and 3->3 (duplicate)
            self.assertEqual(counts["latency_stall"], 1)
            self.assertEqual(counts["error_record"], 1)
            self.assertEqual(counts["unmatched_tool_call"], 1)
            orphan = [a for a in data["anomalies"] if a["kind"] == "unmatched_tool_call"][0]
            self.assertEqual(orphan["call_id"], "c_orphan")
            stall = [a for a in data["anomalies"] if a["kind"] == "latency_stall"][0]
            self.assertEqual(stall["delta_s"], 120.0)

    def test_correlate_timestamp_window_and_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp) / "session.jsonl"
            daemon = Path(tmp) / "daemon.log"
            aws = _fake_aws()
            slack = _fake_slack()
            pem = _fake_pem()
            _write_lines(
                session,
                [
                    json.dumps({"role": "user", "ts": "2026-12-29T13:00:00Z", "text": "start"}),
                    json.dumps({"role": "assistant", "ts": "2026-12-29T13:00:05Z", "text": "ok"}),
                    json.dumps({"role": "user", "ts": "2026-12-29T13:10:00Z", "text": "hangs here"}),
                ],
            )
            _write_lines(
                daemon,
                [
                    "2026-12-29T12:50:00Z INFO early noise",
                    f"2026-12-29T13:09:30Z WARN retry with {aws} and api_key=mysecretval99",
                    json.dumps({"ts": "2026-12-29T13:10:15Z", "msg": f"auth {slack}"}),
                    f"12-29 13:10:40.250 E/Daemon: crash dump {pem}",
                    "2026-12-29T13:30:00Z INFO late noise",
                ],
            )
            proc = _run_cli(
                "correlate",
                str(session),
                "--log",
                str(daemon),
                "--window-sec",
                "120",
                "--max-lines",
                "10",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["mode"], "timestamp_window")
            self.assertEqual(data["anchor_ts"], "2026-12-29T13:10:00Z")
            self.assertEqual(data["total_matched"], 3)
            self.assertEqual(data["returned_count"], 3)
            self.assertFalse(data["truncated"])
            self.assertEqual([item["log_line"] for item in data["lines"]], [2, 3, 4])
            self.assertEqual(data["lines"][0]["offset_s"], -30.0)
            self.assertEqual(data["lines"][1]["offset_s"], 15.0)
            self.assertEqual(data["lines"][2]["offset_s"], 40.25)
            out = proc.stdout
            for secret in (aws, slack, "mysecretval99", "MIIEFAKEKEYBODY"):
                self.assertNotIn(secret, out)
            self.assertIn("[REDACTED", out)

    def test_correlate_tail_fallback_and_max_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            session = Path(tmp) / "no_ts.jsonl"
            daemon = Path(tmp) / "plain.log"
            _write_lines(session, [json.dumps({"role": "user", "text": "no timestamp"})])
            _write_lines(daemon, [f"line {i} password=secret_{i}" for i in range(1, 8)])
            proc = _run_cli(
                "correlate",
                str(session),
                "--log",
                str(daemon),
                "--max-lines",
                "3",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["mode"], "tail_fallback")
            self.assertEqual(data["returned_count"], 3)
            self.assertEqual([x["log_line"] for x in data["lines"]], [5, 6, 7])
            self.assertTrue(data["truncated"])
            self.assertNotIn("secret_7", proc.stdout)

    def test_empty_file_and_invalid_utf8_resilience(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            empty = Path(tmp) / "empty.jsonl"
            empty.write_bytes(b"")
            proc = _run_cli("summary", str(empty), "--json")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(data["total_lines"], 0)
            self.assertFalse(data["unanswered_tail"])

            bad_utf8 = Path(tmp) / "bad_utf8.jsonl"
            bad_utf8.write_bytes(b'{"role":"user","text":"ok \xff\xfe"}\n')
            proc2 = _run_cli("anomalies", str(bad_utf8), "--json")
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            d2 = json.loads(proc2.stdout)
            self.assertEqual(d2["counts_by_kind"]["unanswered_user_tail"], 1)

    def test_fail_closed_missing_directory_symlink_and_bad_args(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            missing = root / "missing.jsonl"
            proc_missing = _run_cli("summary", str(missing), "--json")
            self.assertEqual(proc_missing.returncode, 1)
            self.assertEqual(json.loads(proc_missing.stdout)["error"], "file_not_found")

            d = root / "subdir"
            d.mkdir()
            proc_dir = _run_cli("summary", str(d), "--json")
            self.assertEqual(proc_dir.returncode, 1)
            self.assertEqual(json.loads(proc_dir.stdout)["error"], "not_regular_file")

            real = root / "real.jsonl"
            real.write_text('{"role":"user","text":"hi"}\n', encoding="utf-8")
            link = root / "link.jsonl"
            link.symlink_to(real)
            proc_sym = _run_cli("summary", str(link), "--json")
            self.assertEqual(proc_sym.returncode, 1)
            self.assertEqual(json.loads(proc_sym.stdout)["error"], "symlink_rejected")

            proc_log_sym = _run_cli("correlate", str(real), "--log", str(link), "--json")
            self.assertEqual(proc_log_sym.returncode, 1)
            self.assertEqual(json.loads(proc_log_sym.stdout)["error"], "symlink_rejected")

            proc_bad_tail = _run_cli("timeline", str(real), "--tail", "-1", "--json")
            self.assertEqual(proc_bad_tail.returncode, 1)
            self.assertEqual(json.loads(proc_bad_tail.stdout)["error"], "invalid_argument")

            proc_bad_stale = _run_cli("anomalies", str(real), "--stale-sec", "-5", "--json")
            self.assertEqual(proc_bad_stale.returncode, 1)
            self.assertEqual(json.loads(proc_bad_stale.stdout)["error"], "invalid_argument")


if __name__ == "__main__":
    unittest.main()
