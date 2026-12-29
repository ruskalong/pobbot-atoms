"""Unit and adversarial tests for core/skills/agent-self-evolution and evolve_toolbelt.py."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "core" / "skills" / "agent-self-evolution"
TOOLBELT_CLI = SKILL_DIR / "scripts" / "evolve_toolbelt.py"


def _run_cli(*args: str, cwd: Path | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(TOOLBELT_CLI), *args],
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=timeout,
        check=False,
    )


def _write(path: Path, content: str, executable: bool = False) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    if executable:
        os.chmod(path, 0o755)
    return path


class TestAgentSelfEvolutionSelfChecks(unittest.TestCase):
    def test_toolbelt_executable_and_help(self) -> None:
        self.assertTrue(TOOLBELT_CLI.is_file())
        self.assertTrue(TOOLBELT_CLI.stat().st_mode & stat.S_IXUSR)
        proc = _run_cli("--help")
        self.assertEqual(proc.returncode, 0, proc.stderr)
        for token in ("audit", "scaffold-skill", "validate-skill", "--json"):
            self.assertIn(token, proc.stdout)

    def test_validate_skill_on_self_passes_core_layer(self) -> None:
        proc = _run_cli(
            "validate-skill",
            "--skill-dir",
            str(SKILL_DIR),
            "--layer",
            "core",
            "--json",
        )
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "pass")
        self.assertEqual(report["errors_count"], 0)
        self.assertTrue(
            any("test_agent_self_evolution.py" in p for p in report["paired_tests"]),
            f"expected self test in paired_tests: {report['paired_tests']}",
        )
        self.assertEqual(len(report["scripts_checked"]), 1)
        self.assertTrue(report["scripts_checked"][0]["executable"])
        self.assertTrue(report["scripts_checked"][0]["syntax_ok"])
        self.assertTrue(report["scripts_checked"][0]["help_ok"])
        self.assertTrue(report["scripts_checked"][0]["advertises_json"])

    def test_audit_on_real_repo_reports_agent_self_evolution_bound_and_tested(self) -> None:
        proc = _run_cli("audit", "--core", str(REPO_ROOT), "--json")
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        report = json.loads(proc.stdout)
        self.assertEqual(report["status"], "pass")
        summary = report["summary"]
        self.assertGreater(summary["total_agents"], 0)
        self.assertGreater(summary["script_backed_agents"], 0)
        self.assertEqual(summary["hard_errors_count"], 0)

        skills_by_slug = {s["slug"]: s for s in report["skills"]}
        self.assertIn("agent-self-evolution", skills_by_slug)
        ase = skills_by_slug["agent-self-evolution"]
        self.assertFalse(ase["is_unbound"])
        self.assertIn("team-audit", ase["bound_agents"])
        self.assertIn("team-build", ase["bound_agents"])
        self.assertTrue(ase["paired_tests"])


class TestAuditSubcommand(unittest.TestCase):
    def test_audit_detects_unbound_untested_non_exec_and_broken_help(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            _write(
                root / "core/agents/review-code.md",
                '---\nname: review-code\ndescription: "Reviews code."\nsubagent: true\nmainAgent: false\ntools: [read_file]\n---\n# Review\n',
            )
            _write(
                root / "core/agents/note-edit.md",
                '---\nname: note-edit\ndescription: "Edits notes."\nsubagent: true\nmainAgent: false\ntools: [read_file]\n---\n# Note\n',
            )
            _write(
                root / "core/manifest.json",
                json.dumps(
                    {
                        "schema_version": 1,
                        "agents": ["review-code", "note-edit"],
                        "skill_bindings": {"bound-skill": ["review-code"]},
                    }
                ),
            )
            _write(
                root / "core/skills/bound-skill/SKILL.md",
                '---\nname: bound-skill\ndescription: "Bound skill."\n---\n# bound-skill\n',
            )
            _write(
                root / "core/skills/bound-skill/scripts/good_check.py",
                "#!/usr/bin/env python3\nimport argparse\np=argparse.ArgumentParser()\np.add_argument('--json', action='store_true')\np.parse_args()\n",
                executable=True,
            )
            _write(
                root / "tests/test_good_check.py",
                "import unittest\n# references good_check.py\n",
            )
            # Orphan skill with non-executable broken script and no test
            _write(
                root / "core/skills/orphan-skill/SKILL.md",
                '---\nname: orphan-skill\ndescription: "Orphan skill."\n---\n# orphan-skill\n',
            )
            _write(
                root / "core/skills/orphan-skill/scripts/broken_tool.py",
                "#!/usr/bin/env python3\nimport sys\nsys.exit(2)\n",
                executable=False,
            )

            proc = _run_cli("audit", "--core", str(root), "--json")
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            self.assertEqual(report["status"], "fail")
            self.assertEqual(report["summary"]["total_agents"], 2)
            self.assertEqual(report["summary"]["script_backed_agents"], 1)
            self.assertEqual(report["summary"]["prose_only_agents"], 1)
            self.assertIn("orphan-skill", report["anomalies"]["unbound_skills"])
            self.assertIn("core/skills/orphan-skill/scripts/broken_tool.py", report["anomalies"]["scripts_missing_tests"])
            self.assertIn("core/skills/orphan-skill/scripts/broken_tool.py", report["anomalies"]["scripts_missing_exec_bit"])
            self.assertEqual(len(report["anomalies"]["scripts_failing_help"]), 1)
            priorities = [c["priority"] for c in report["evolution_candidates"]]
            self.assertIn("P0", priorities)
            self.assertIn("P1", priorities)
            self.assertIn("P2", priorities)


class TestScaffoldSkillSubcommand(unittest.TestCase):
    def test_dry_run_does_not_write_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = _run_cli(
                "scaffold-skill",
                "--root",
                str(root),
                "--layer",
                "core",
                "--slug",
                "contract-parity",
                "--script",
                "check_contract.py",
                "--class",
                "contract",
                "--bind-agent",
                "review-code",
                "--dry-run",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["dry_run"])
            self.assertEqual(report["created_files"], [])
            self.assertEqual(len(report["planned_files"]), 3)
            self.assertEqual(report["recommended_manifest_binding"], {"contract-parity": ["review-code"]})
            self.assertFalse((root / "core/skills/contract-parity").exists())

    def test_scaffold_core_python_skill_passes_validate_with_run_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = _run_cli(
                "scaffold-skill",
                "--root",
                str(root),
                "--layer",
                "core",
                "--slug",
                "fsm-guard",
                "--script",
                "check_fsm.py",
                "--class",
                "fsm",
                "--bind-agent",
                "qa-admin",
                "--bind-agent",
                "review-code",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            scaf = json.loads(proc.stdout)
            self.assertEqual(scaf["status"], "pass")
            self.assertEqual(len(scaf["created_files"]), 3)

            # Overwrite without --force must fail closed
            dup = _run_cli(
                "scaffold-skill",
                "--root",
                str(root),
                "--layer",
                "core",
                "--slug",
                "fsm-guard",
                "--script",
                "check_fsm.py",
                "--class",
                "fsm",
                "--json",
            )
            self.assertEqual(dup.returncode, 1)
            self.assertIn("--force", json.loads(dup.stdout)["errors"][0])

            # Validate scaffolded skill including running generated unittest suite
            val = _run_cli(
                "validate-skill",
                "--skill-dir",
                str(root / "core/skills/fsm-guard"),
                "--layer",
                "core",
                "--run-tests",
                "--json",
            )
            self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
            vrep = json.loads(val.stdout)
            self.assertEqual(vrep["status"], "pass")
            self.assertEqual(vrep["errors_count"], 0)
            self.assertEqual(len(vrep["test_runs"]), 1)
            self.assertTrue(vrep["test_runs"][0]["passed"])

    def test_scaffold_private_shell_skill_passes_validate_with_run_tests(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proc = _run_cli(
                "scaffold-skill",
                "--root",
                str(root),
                "--layer",
                "private",
                "--slug",
                "e2e-smoke",
                "--script",
                "run_smoke.sh",
                "--class",
                "e2e",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            val = _run_cli(
                "validate-skill",
                "--skill-dir",
                str(root / "skills/e2e-smoke"),
                "--layer",
                "private",
                "--run-tests",
                "--json",
            )
            self.assertEqual(val.returncode, 0, val.stdout + val.stderr)
            vrep = json.loads(val.stdout)
            self.assertEqual(vrep["status"], "pass")
            self.assertTrue(vrep["test_runs"][0]["passed"])

    def test_scaffold_rejects_traversal_invalid_slugs_and_symlinks(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "workspace"
            root.mkdir()

            bad_cases = [
                ("--slug", "../escape", "--script", "ok.py"),
                ("--slug", "Bad_Slug", "--script", "ok.py"),
                ("--slug", "valid-slug", "--script", "../evil.py"),
                ("--slug", "valid-slug", "--script", "not_allowed.txt"),
            ]
            for s_flag, s_val, sc_flag, sc_val in bad_cases:
                proc = _run_cli(
                    "scaffold-skill",
                    "--root",
                    str(root),
                    "--layer",
                    "core",
                    s_flag,
                    s_val,
                    sc_flag,
                    sc_val,
                    "--class",
                    "security",
                    "--json",
                )
                self.assertEqual(proc.returncode, 1, f"expected rejection for {s_val} / {sc_val}")
                self.assertEqual(json.loads(proc.stdout)["status"], "fail")

            # Reject symlinked skills directory escaping workspace
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (root / "core").mkdir()
            (root / "core/skills").symlink_to(outside)
            sym_proc = _run_cli(
                "scaffold-skill",
                "--root",
                str(root),
                "--layer",
                "core",
                "--slug",
                "safe-slug",
                "--script",
                "safe_check.py",
                "--class",
                "security",
                "--json",
            )
            self.assertEqual(sym_proc.returncode, 1)
            self.assertIn("symlink", json.loads(sym_proc.stdout)["errors"][0].lower())


class TestValidateSkillSubcommand(unittest.TestCase):
    def test_validate_catches_cjk_home_path_secret_symlink_syntax_and_missing_exec(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            skill_dir = root / "core/skills/bad-skill"
            fake_home = "/Users" + "/alice/private"
            fake_tok = "ghp_" + "1234567890abcdef"
            _write(
                skill_dir / "SKILL.md",
                (
                    '---\nname: bad-skill\ndescription: "Bad skill."\n---\n\n'
                    "# bad-skill\n\n"
                    "\u4e2d\u6587\u8bf4\u660e\u4e0d\u5e94\u51fa\u73b0\u5728\u6b63\u6587\u3002\n"
                    f"Path: {fake_home}\n"
                    f"Token: {fake_tok}\n"
                ),
            )
            _write(
                skill_dir / "scripts/broken.py",
                "def broken(:\n  pass\n",
                executable=False,
            )
            ext = root / "ext.py"
            _write(ext, "print('hi')\n", executable=True)
            (skill_dir / "scripts/link.py").symlink_to(ext)

            proc = _run_cli(
                "validate-skill",
                "--skill-dir",
                str(skill_dir),
                "--layer",
                "core",
                "--json",
            )
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            rules = {f["rule"] for f in report["findings"]}
            self.assertIn("core_body_non_english", rules)
            self.assertIn("leak_home_path", rules)
            self.assertIn("leak_secret_pattern", rules)
            self.assertIn("script_not_executable", rules)
            self.assertIn("script_syntax_error", rules)
            self.assertIn("script_symlink", rules)
            self.assertIn("script_missing_paired_test", rules)


if __name__ == "__main__":
    unittest.main()
