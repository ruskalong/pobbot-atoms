"""Adversarial red-green unit and integration tests for tdd-coverage-gate."""

from __future__ import annotations

import json
import os
import shutil
import stat
import subprocess
import sys
import tempfile
import textwrap
import unittest
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPT_PATH = SKILL_DIR / "scripts" / "measure_coverage.py"


def _run_cli(*args: str, env_override: dict[str, str] | None = None, timeout: int = 30) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    if env_override:
        env.update(env_override)
    return subprocess.run(
        [sys.executable, "-B", str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        env=env,
        timeout=timeout,
        check=False,
    )


def _assert_base_schema(tc: unittest.TestCase, payload: dict) -> None:
    required_keys = {
        "ok",
        "passed",
        "language",
        "threshold_pct",
        "line_coverage_pct",
        "function_coverage_pct",
        "files",
        "uncovered_functions",
        "error_code",
    }
    tc.assertTrue(required_keys.issubset(payload.keys()), f"missing keys: {required_keys - set(payload.keys())}")
    tc.assertIsInstance(payload["ok"], bool)
    tc.assertIsInstance(payload["passed"], bool)
    tc.assertIsInstance(payload["files"], list)
    tc.assertIsInstance(payload["uncovered_functions"], list)


class TestTddCoverageGateCLI(unittest.TestCase):
    def test_executable_and_help_advertises_json(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file())
        self.assertTrue(SCRIPT_PATH.stat().st_mode & stat.S_IXUSR, "measure_coverage.py must be executable")
        root_help = _run_cli("--help")
        self.assertEqual(root_help.returncode, 0, root_help.stderr)
        self.assertIn("--json", root_help.stdout)
        self.assertIn("parse", root_help.stdout)

        parse_help = _run_cli("parse", "--help")
        self.assertEqual(parse_help.returncode, 0, parse_help.stderr)
        self.assertIn("--json", parse_help.stdout)
        self.assertIn("llvm-cov", parse_help.stdout)
        self.assertIn("go-cover", parse_help.stdout)
        self.assertIn("lcov", parse_help.stdout)
        self.assertIn("istanbul", parse_help.stdout)

    def test_python_pass_auto_detect_and_dogfood(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "sample_py"
            (repo / "pkg").mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "pyproject.toml").write_text('[project]\nname = "sample"\n', encoding="utf-8")
            (repo / "pkg" / "__init__.py").write_text("", encoding="utf-8")
            (repo / "pkg" / "calc.py").write_text(
                textwrap.dedent(
                    '''
                    """Tiny math helpers."""

                    def add(a: int, b: int) -> int:
                        """Add two integers."""
                        return a + b

                    def safe_div(a: float, b: float) -> float:
                        if b == 0:
                            raise ValueError("zero divisor")
                        return a / b

                    class Accumulator:
                        def __init__(self) -> None:
                            self.total = 0

                        def push(self, value: int) -> int:
                            self.total += value
                            return self.total
                    '''
                ).lstrip(),
                encoding="utf-8",
            )
            (repo / "tests" / "test_calc.py").write_text(
                textwrap.dedent(
                    """
                    import unittest
                    from pkg.calc import Accumulator, add, safe_div

                    class TestCalc(unittest.TestCase):
                        def test_all(self):
                            self.assertEqual(add(2, 3), 5)
                            self.assertEqual(safe_div(6, 2), 3.0)
                            with self.assertRaises(ValueError):
                                safe_div(1, 0)
                            acc = Accumulator()
                            self.assertEqual(acc.push(4), 4)
                    """
                ).lstrip(),
                encoding="utf-8",
            )

            proc = _run_cli("--lang", "auto", "--repo", str(repo), "--target", "pkg/calc.py", "--threshold", "85", "--json")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            payload = json.loads(proc.stdout)
            _assert_base_schema(self, payload)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["language"], "python")
            self.assertEqual(payload["line_coverage_pct"], 100.0)
            self.assertEqual(payload["function_coverage_pct"], 100.0)
            self.assertEqual(payload["uncovered_functions"], [])
            self.assertIsNone(payload["error_code"])

    def test_python_fail_below_threshold_lists_uncovered_functions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "low_cov_py"
            (repo / "tests").mkdir(parents=True)
            (repo / "engine.py").write_text(
                textwrap.dedent(
                    """
                    def covered_add(a, b):
                        return a + b

                    def uncovered_branchy(x):
                        if x > 10:
                            return x * 2
                        if x > 0:
                            return x + 1
                        return 0

                    def uncovered_dead():
                        a = 1
                        b = 2
                        return a + b
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            (repo / "tests" / "test_engine.py").write_text(
                textwrap.dedent(
                    """
                    import unittest
                    from engine import covered_add

                    class TestEngine(unittest.TestCase):
                        def test_add(self):
                            self.assertEqual(covered_add(1, 2), 3)
                    """
                ).lstrip(),
                encoding="utf-8",
            )

            proc = _run_cli("--lang", "python", "--repo", str(repo), "--target", "engine.py", "--threshold", "85", "--json")
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            _assert_base_schema(self, payload)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["error_code"], "E_COVERAGE_BELOW_THRESHOLD")
            self.assertLess(payload["line_coverage_pct"], 85.0)
            uncov_names = {f["name"] for f in payload["uncovered_functions"]}
            self.assertEqual(uncov_names, {"uncovered_branchy", "uncovered_dead"})
            self.assertTrue(len(payload["files"][0]["uncovered_lines"]) >= 5)

    def test_python_custom_test_cmd_and_exclude_ui_glue(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "custom_py"
            (repo / "app").mkdir(parents=True)
            (repo / "tests").mkdir()
            (repo / "app" / "core.py").write_text(
                "def greet(name):\n    return f'hello {name}'\n",
                encoding="utf-8",
            )
            (repo / "app" / "ui_view.py").write_text(
                "def render():\n    a = 1\n    b = 2\n    c = 3\n    return a + b + c\n",
                encoding="utf-8",
            )
            (repo / "tests" / "test_core.py").write_text(
                "import unittest\nfrom app.core import greet\nclass T(unittest.TestCase):\n    def test_g(self): self.assertEqual(greet('x'), 'hello x')\n",
                encoding="utf-8",
            )

            # Without --exclude: ui_view.py drags total below 85%
            proc_fail = _run_cli(
                "--lang", "python",
                "--repo", str(repo),
                "--target", "app",
                "--test-cmd", f"{sys.executable} -B -m unittest discover -s tests",
                "--threshold", "85",
                "--json",
            )
            self.assertEqual(proc_fail.returncode, 1)
            self.assertEqual(json.loads(proc_fail.stdout)["error_code"], "E_COVERAGE_BELOW_THRESHOLD")

            # With --exclude for UI view glue: core.py hits 100%
            proc_ok = _run_cli(
                "--lang", "python",
                "--repo", str(repo),
                "--target", "app",
                "--exclude", "*_view.py",
                "--test-cmd", f"{sys.executable} -B -m unittest discover -s tests",
                "--threshold", "85",
                "--json",
            )
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout)
            payload = json.loads(proc_ok.stdout)
            self.assertTrue(payload["passed"])
            self.assertEqual(payload["line_coverage_pct"], 100.0)
            self.assertEqual(payload["excluded_count"], 1)

    def test_python_test_failure_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "fail_test"
            (repo / "tests").mkdir(parents=True)
            (repo / "mod.py").write_text("def f():\n    return 1\n", encoding="utf-8")
            (repo / "tests" / "test_mod.py").write_text(
                "import unittest\nfrom mod import f\nclass T(unittest.TestCase):\n    def test_fail(self): self.assertEqual(f(), 99)\n",
                encoding="utf-8",
            )
            proc = _run_cli("--lang", "python", "--repo", str(repo), "--target", "mod.py", "--json")
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["error_code"], "E_TEST_FAILED")

    def test_python_unimported_target_reports_zero_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "unimported"
            (repo / "tests").mkdir(parents=True)
            (repo / "used.py").write_text("def ok():\n    return True\n", encoding="utf-8")
            (repo / "orphan.py").write_text("def never_called():\n    return 42\n", encoding="utf-8")
            (repo / "tests" / "test_used.py").write_text(
                "import unittest\nfrom used import ok\nclass T(unittest.TestCase):\n    def test_ok(self): self.assertTrue(ok())\n",
                encoding="utf-8",
            )
            proc = _run_cli("--lang", "python", "--repo", str(repo), "--target", "orphan.py", "--json")
            self.assertEqual(proc.returncode, 1)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertFalse(payload["passed"])
            self.assertEqual(payload["line_coverage_pct"], 0.0)
            self.assertEqual(payload["uncovered_functions"][0]["name"], "never_called")

    def test_parse_llvm_cov_pass_boundary_fail_and_malformed(self) -> None:
        fake_home_prefix = "/" + "Users" + "/demo_dev"
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            # Boundary 85.0%
            boundary_doc = {
                "data": [
                    {
                        "files": [
                            {
                                "filename": f"{fake_home_prefix}/repo/src/lib.rs",
                                "summary": {
                                    "lines": {"count": 20, "covered": 17, "percent": 85.0},
                                    "functions": {"count": 4, "covered": 3, "percent": 75.0},
                                },
                                "segments": [[10, 1, 0, True, True, False], [15, 1, 3, True, True, False]],
                            }
                        ],
                        "functions": [
                            {"name": "covered_fn", "count": 5, "filenames": [f"{fake_home_prefix}/repo/src/lib.rs"], "regions": [[1, 1, 5, 1, 5]]},
                            {"name": "missing_fn", "count": 0, "filenames": [f"{fake_home_prefix}/repo/src/lib.rs"], "regions": [[10, 1, 12, 1, 0]]},
                        ],
                        "totals": {
                            "lines": {"count": 20, "covered": 17, "percent": 85.0},
                            "functions": {"count": 4, "covered": 3, "percent": 75.0},
                        },
                    }
                ]
            }
            p_ok = d / "llvm_85.json"
            p_ok.write_text(json.dumps(boundary_doc), encoding="utf-8")
            res_ok = _run_cli("parse", "--format", "llvm-cov", "--input", str(p_ok), "--threshold", "85", "--json")
            self.assertEqual(res_ok.returncode, 0, res_ok.stdout)
            pay_ok = json.loads(res_ok.stdout)
            _assert_base_schema(self, pay_ok)
            self.assertTrue(pay_ok["ok"])
            self.assertTrue(pay_ok["passed"])
            self.assertEqual(pay_ok["line_coverage_pct"], 85.0)
            self.assertEqual(pay_ok["function_coverage_pct"], 75.0)
            self.assertNotIn(fake_home_prefix, res_ok.stdout)
            self.assertEqual(pay_ok["uncovered_functions"][0]["name"], "missing_fn")
            self.assertEqual(pay_ok["files"][0]["uncovered_lines"], [10])

            # Failing 84.0%
            boundary_doc["data"][0]["files"][0]["summary"]["lines"] = {"count": 25, "covered": 21, "percent": 84.0}
            boundary_doc["data"][0]["totals"]["lines"] = {"count": 25, "covered": 21, "percent": 84.0}
            p_fail = d / "llvm_84.json"
            p_fail.write_text(json.dumps(boundary_doc), encoding="utf-8")
            res_fail = _run_cli("parse", "--format", "llvm-cov", "--input", str(p_fail), "--threshold", "85", "--json")
            self.assertEqual(res_fail.returncode, 1)
            pay_fail = json.loads(res_fail.stdout)
            self.assertTrue(pay_fail["ok"])
            self.assertFalse(pay_fail["passed"])
            self.assertEqual(pay_fail["error_code"], "E_COVERAGE_BELOW_THRESHOLD")

            # Strict func threshold failure
            res_func_fail = _run_cli(
                "parse", "--format", "llvm-cov", "--input", str(p_ok),
                "--threshold", "85", "--func-threshold", "85", "--json",
            )
            self.assertEqual(res_func_fail.returncode, 1)
            self.assertEqual(json.loads(res_func_fail.stdout)["error_code"], "E_FUNC_COVERAGE_BELOW_THRESHOLD")

            # Malformed JSON
            p_bad = d / "bad.json"
            p_bad.write_text("{not valid json", encoding="utf-8")
            res_bad = _run_cli("parse", "--format", "llvm-cov", "--input", str(p_bad), "--json")
            self.assertEqual(res_bad.returncode, 1)
            self.assertEqual(json.loads(res_bad.stdout)["error_code"], "E_PARSE_ERROR")

            # Missing data array
            p_empty_data = d / "empty_data.json"
            p_empty_data.write_text('{"data": []}', encoding="utf-8")
            res_ed = _run_cli("parse", "--format", "llvm-cov", "--input", str(p_empty_data), "--json")
            self.assertEqual(res_ed.returncode, 1)
            self.assertEqual(json.loads(res_ed.stdout)["error_code"], "E_PARSE_ERROR")

    def test_parse_go_cover_pass_boundary_fail_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            pass_txt = d / "go_pass.txt"
            pass_txt.write_text(
                textwrap.dedent(
                    """
                    example.com/pkg/math.go:5:     Add      100.0%
                    example.com/pkg/math.go:12:    Sub      100.0%
                    example.com/pkg/view.go:8:     Render   0.0%
                    total:                         (statements)    85.0%
                    """
                ).lstrip(),
                encoding="utf-8",
            )
            r_ok = _run_cli("parse", "--format", "go-cover", "--input", str(pass_txt), "--threshold", "85", "--json")
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout)
            p_ok = json.loads(r_ok.stdout)
            _assert_base_schema(self, p_ok)
            self.assertEqual(p_ok["line_coverage_pct"], 85.0)
            self.assertEqual(p_ok["uncovered_functions"][0]["name"], "Render")

            # Filter excludes view.go -> 100.0%
            r_filt = _run_cli("parse", "--format", "go-cover", "--input", str(pass_txt), "--exclude", "*view.go", "--json")
            self.assertEqual(r_filt.returncode, 0, r_filt.stdout)
            self.assertEqual(json.loads(r_filt.stdout)["line_coverage_pct"], 100.0)

            # Fail < 85%
            fail_txt = d / "go_fail.txt"
            fail_txt.write_text(
                "example.com/pkg/math.go:5:\tAdd\t100.0%\nexample.com/pkg/math.go:12:\tDiv\t0.0%\ntotal:\t(statements)\t60.0%\n",
                encoding="utf-8",
            )
            r_fail = _run_cli("parse", "--format", "go-cover", "--input", str(fail_txt), "--threshold", "85", "--json")
            self.assertEqual(r_fail.returncode, 1)
            self.assertEqual(json.loads(r_fail.stdout)["error_code"], "E_COVERAGE_BELOW_THRESHOLD")

            # Malformed
            bad_txt = d / "go_bad.txt"
            bad_txt.write_text("random prose without cover stats\n", encoding="utf-8")
            r_bad = _run_cli("parse", "--format", "go-cover", "--input", str(bad_txt), "--json")
            self.assertEqual(r_bad.returncode, 1)
            self.assertEqual(json.loads(r_bad.stdout)["error_code"], "E_PARSE_ERROR")

    def test_parse_lcov_pass_boundary_fail_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            lcov_85 = d / "lcov_85.info"
            lines = ["TN:", "SF:src/core.js", "FN:1,run", "FN:10,unused", "FNDA:3,run", "FNDA:0,unused", "FNF:2", "FNH:1"]
            for i in range(1, 21):
                lines.append(f"DA:{i},{1 if i <= 17 else 0}")
            lines.extend(["LF:20", "LH:17", "end_of_record"])
            lcov_85.write_text("\n".join(lines) + "\n", encoding="utf-8")

            r_ok = _run_cli("parse", "--format", "lcov", "--input", str(lcov_85), "--threshold", "85", "--json")
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout)
            pay = json.loads(r_ok.stdout)
            _assert_base_schema(self, pay)
            self.assertEqual(pay["line_coverage_pct"], 85.0)
            self.assertEqual(pay["function_coverage_pct"], 50.0)
            self.assertEqual(pay["files"][0]["uncovered_lines"], [18, 19, 20])
            self.assertEqual(pay["uncovered_functions"][0]["name"], "unused")

            r_fail = _run_cli("parse", "--format", "lcov", "--input", str(lcov_85), "--threshold", "90", "--json")
            self.assertEqual(r_fail.returncode, 1)
            self.assertEqual(json.loads(r_fail.stdout)["error_code"], "E_COVERAGE_BELOW_THRESHOLD")

            bad = d / "bad.info"
            bad.write_text("not an lcov file\n", encoding="utf-8")
            r_bad = _run_cli("parse", "--format", "lcov", "--input", str(bad), "--json")
            self.assertEqual(r_bad.returncode, 1)
            self.assertEqual(json.loads(r_bad.stdout)["error_code"], "E_PARSE_ERROR")

    def test_parse_istanbul_pass_boundary_fail_and_malformed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            ist = {
                "total": {
                    "lines": {"total": 40, "covered": 34, "pct": 85.0},
                    "functions": {"total": 10, "covered": 9, "pct": 90.0},
                },
                "src/core.ts": {
                    "lines": {"total": 20, "covered": 20, "pct": 100.0},
                    "functions": {"total": 5, "covered": 5, "pct": 100.0},
                },
                "src/ui/Panel.tsx": {
                    "lines": {"total": 20, "covered": 14, "pct": 70.0},
                    "functions": {"total": 5, "covered": 4, "pct": 80.0},
                },
            }
            p_ist = d / "coverage-summary.json"
            p_ist.write_text(json.dumps(ist), encoding="utf-8")
            r_ok = _run_cli("parse", "--format", "istanbul", "--input", str(p_ist), "--threshold", "85", "--json")
            self.assertEqual(r_ok.returncode, 0, r_ok.stdout)
            pay = json.loads(r_ok.stdout)
            _assert_base_schema(self, pay)
            self.assertEqual(pay["line_coverage_pct"], 85.0)
            self.assertEqual(pay["function_coverage_pct"], 90.0)

            r_fail = _run_cli("parse", "--format", "istanbul", "--input", str(p_ist), "--target", "src/ui/Panel.tsx", "--threshold", "85", "--json")
            self.assertEqual(r_fail.returncode, 1)
            pay_f = json.loads(r_fail.stdout)
            self.assertEqual(pay_f["line_coverage_pct"], 70.0)
            self.assertEqual(pay_f["error_code"], "E_COVERAGE_BELOW_THRESHOLD")

            p_bad = d / "bad_ist.json"
            p_bad.write_text('{"foo": "bar"}', encoding="utf-8")
            r_bad = _run_cli("parse", "--format", "istanbul", "--input", str(p_bad), "--json")
            self.assertEqual(r_bad.returncode, 1)
            self.assertEqual(json.loads(r_bad.stdout)["error_code"], "E_PARSE_ERROR")

    @unittest.skipUnless(shutil.which("go") is not None, "go not installed")
    def test_go_end_to_end_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "go_sample"
            repo.mkdir()
            (repo / "go.mod").write_text("module example.com/sample\n\ngo 1.22\n", encoding="utf-8")
            (repo / "math.go").write_text(
                "package sample\nfunc Add(a, b int) int { return a + b }\nfunc Sub(a, b int) int { return a - b }\n",
                encoding="utf-8",
            )
            (repo / "math_test.go").write_text(
                "package sample\nimport \"testing\"\nfunc TestAdd(t *testing.T) { if Add(2, 3) != 5 { t.Fatal(\"bad\") } }\n",
                encoding="utf-8",
            )
            proc_fail = _run_cli("--lang", "auto", "--repo", str(repo), "--threshold", "85", "--json", timeout=60)
            self.assertEqual(proc_fail.returncode, 1)
            pf = json.loads(proc_fail.stdout)
            self.assertTrue(pf["ok"])
            self.assertFalse(pf["passed"])
            self.assertEqual(pf["language"], "go")
            self.assertEqual(pf["line_coverage_pct"], 50.0)
            self.assertEqual(pf["uncovered_functions"][0]["name"], "Sub")

            (repo / "math_test.go").write_text(
                "package sample\nimport \"testing\"\nfunc TestAll(t *testing.T) { if Add(2, 3) != 5 || Sub(5, 2) != 3 { t.Fatal(\"bad\") } }\n",
                encoding="utf-8",
            )
            proc_ok = _run_cli("--lang", "go", "--repo", str(repo), "--threshold", "85", "--json", timeout=60)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            po = json.loads(proc_ok.stdout)
            self.assertTrue(po["passed"])
            self.assertEqual(po["line_coverage_pct"], 100.0)

    @unittest.skipUnless(shutil.which("node") is not None, "node not installed")
    def test_node_end_to_end_coverage(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "node_sample"
            repo.mkdir()
            (repo / "package.json").write_text('{"name": "sample", "type": "module"}\n', encoding="utf-8")
            (repo / "math.js").write_text(
                "export function add(a, b) { return a + b; }\nexport function unused(x) { return x * 2; }\n",
                encoding="utf-8",
            )
            (repo / "math.test.js").write_text(
                "import test from 'node:test';\nimport assert from 'node:assert/strict';\nimport { add } from './math.js';\ntest('add', () => assert.equal(add(1, 2), 3));\n",
                encoding="utf-8",
            )
            proc_ok = _run_cli("--lang", "auto", "--repo", str(repo), "--target", "math.js", "--threshold", "50", "--json", timeout=60)
            self.assertEqual(proc_ok.returncode, 0, proc_ok.stdout + proc_ok.stderr)
            pay = json.loads(proc_ok.stdout)
            self.assertTrue(pay["ok"])
            self.assertTrue(pay["passed"])
            self.assertEqual(pay["language"], "node")
            self.assertGreaterEqual(pay["line_coverage_pct"], 50.0)

    def test_rust_missing_tool_fails_closed_without_fake_pass(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "rust_empty"
            repo.mkdir()
            (repo / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\nedition = "2021"\n', encoding="utf-8")
            proc = _run_cli(
                "--lang", "rust",
                "--repo", str(repo),
                "--threshold", "85",
                "--json",
                env_override={"PATH": "/nonexistent"},
            )
            self.assertEqual(proc.returncode, 1)
            pay = json.loads(proc.stdout)
            self.assertFalse(pay["ok"])
            self.assertFalse(pay["passed"])
            self.assertTrue(pay.get("tool_missing"))
            self.assertEqual(pay["error_code"], "E_TOOL_MISSING")
            self.assertIn("cargo-llvm-cov", pay.get("install_hint", ""))

    def test_adversarial_symlink_traversal_empty_and_redaction(self) -> None:
        fake_secret = "sk-" + "live-" + "A1B2C3D4E5F6G7H8I9"
        fake_home = "/" + "Users" + "/private_alice"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_file = root / "real.json"
            real_file.write_text('{"data": []}', encoding="utf-8")
            sym_file = root / "sym.json"
            sym_file.symlink_to(real_file)

            # Symlink input rejected
            r_sym = _run_cli("parse", "--format", "llvm-cov", "--input", str(sym_file), "--json")
            self.assertEqual(r_sym.returncode, 1)
            self.assertEqual(json.loads(r_sym.stdout)["error_code"], "E_INVALID_PATH")

            # Traversal rejected on parse --input
            r_trav = _run_cli("parse", "--format", "llvm-cov", "--input", "../escape.json", "--json")
            self.assertEqual(r_trav.returncode, 1)
            self.assertEqual(json.loads(r_trav.stdout)["error_code"], "E_INVALID_PATH")

            # Traversal rejected on measure --target
            repo = root / "repo"
            repo.mkdir()
            (repo / "a.py").write_text("x = 1\n", encoding="utf-8")
            r_mt = _run_cli("--lang", "python", "--repo", str(repo), "--target", "../outside.py", "--json")
            self.assertEqual(r_mt.returncode, 1)
            self.assertEqual(json.loads(r_mt.stdout)["error_code"], "E_INVALID_PATH")

            # Symlink --target rejected
            sym_t = repo / "link.py"
            sym_t.symlink_to(real_file)
            r_st = _run_cli("--lang", "python", "--repo", str(repo), "--target", "link.py", "--json")
            self.assertEqual(r_st.returncode, 1)
            self.assertEqual(json.loads(r_st.stdout)["error_code"], "E_INVALID_PATH")

            # Empty artifact rejected
            empty_f = root / "empty.info"
            empty_f.write_text("   \n", encoding="utf-8")
            r_emp = _run_cli("parse", "--format", "lcov", "--input", str(empty_f), "--json")
            self.assertEqual(r_emp.returncode, 1)
            self.assertEqual(json.loads(r_emp.stdout)["error_code"], "E_PARSE_ERROR")

            # Invalid threshold rejected
            r_thr = _run_cli("--lang", "python", "--repo", str(repo), "--threshold", "120", "--json")
            self.assertEqual(r_thr.returncode, 1)
            self.assertEqual(json.loads(r_thr.stdout)["error_code"], "E_INVALID_ARGS")

            # Secret and home-path redaction in error output
            leak_lcov = root / "leak.info"
            leak_lcov.write_text(
                f"SF:{fake_home}/proj/mod.js\nFN:1,tok_{fake_secret}\nFNDA:0,tok_{fake_secret}\nDA:1,0\nLF:1\nLH:0\nend_of_record\n",
                encoding="utf-8",
            )
            r_leak = _run_cli("parse", "--format", "lcov", "--input", str(leak_lcov), "--json")
            self.assertEqual(r_leak.returncode, 1)
            self.assertNotIn(fake_secret, r_leak.stdout)
            self.assertNotIn(fake_home, r_leak.stdout)
            self.assertIn("[REDACTED]", r_leak.stdout)


if __name__ == "__main__":
    unittest.main()
