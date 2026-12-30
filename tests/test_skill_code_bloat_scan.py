#!/usr/bin/env python3
"""Unit tests for code-bloat-scan (HTML/CSS/MJS/CJS, inline blocks, ratchet, git-diff)."""

from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

SKILL_DIR = Path(__file__).resolve().parents[1] / "core" / "skills" / "code-bloat-scan"
SCRIPT = SKILL_DIR / "scripts" / "scan_code_bloat.py"
SKILL_MD = SKILL_DIR / "SKILL.md"


def _load_scanner():
    spec = importlib.util.spec_from_file_location("scan_code_bloat_mod", str(SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


SCANNER = _load_scanner()


def _run_scan(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT), *args],
        cwd=str(cwd) if cwd else None,
        capture_output=True,
        text=True,
        check=False,
        timeout=20,
    )


def _git(repo: Path, *args: str) -> None:
    env = dict(os.environ)
    env.update(
        {
            "GIT_AUTHOR_NAME": "Test User",
            "GIT_AUTHOR_EMAIL": "test@example.com",
            "GIT_COMMITTER_NAME": "Test User",
            "GIT_COMMITTER_EMAIL": "test@example.com",
        }
    )
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        env=env,
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    if proc.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {proc.stderr or proc.stdout}")


class TestExtensionsAndWebFiles(unittest.TestCase):
    def test_scans_html_css_mjs_cjs_by_default(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "styles.css").write_text("\n".join(f".c{i} {{ color: red; }}" for i in range(420)), encoding="utf-8")
            mjs_fn = ["export function giantMjs() {"] + ["  const x = 1;"] * 85 + ["}"]
            (root / "app.mjs").write_text("\n".join(mjs_fn), encoding="utf-8")
            cjs_fn = ["function giantCjs() {"] + ["  const y = 2;"] * 85 + ["}"]
            (root / "legacy.cjs").write_text("\n".join(cjs_fn), encoding="utf-8")
            (root / "index.html").write_text("<html><body>ok</body></html>\n", encoding="utf-8")

            proc = _run_scan("--root", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["files_scanned"], 4)
            oversized_paths = {f["path"] for f in report["oversized_files"]}
            self.assertIn("styles.css", oversized_paths)
            fn_paths = {f["path"]: f["name"] for f in report["oversized_functions"]}
            self.assertEqual(fn_paths.get("app.mjs"), "giantMjs")
            self.assertEqual(fn_paths.get("legacy.cjs"), "giantCjs")

    def test_css_hard_violation_fails_with_exit_2(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "mega.css").write_text("\n".join(f".r{i} {{ margin: 0; }}" for i in range(1510)), encoding="utf-8")
            proc = _run_scan("--root", str(root), "--fail-on-hard", "--json")
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertFalse(report["ok"])
            self.assertEqual(report["summary"]["hard_files"], 1)
            self.assertEqual(report["oversized_files"][0]["path"], "mega.css")

    def test_ignores_wrangler_dir_by_default(self) -> None:
        self.assertIn(".wrangler", SCANNER.DEFAULT_IGNORE_DIRS)
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / ".wrangler" / "tmp").mkdir(parents=True)
            (root / ".wrangler" / "tmp" / "bundle.mjs").write_text(
                "\n".join(f"export const w{i} = {i};" for i in range(1600)) + "\n",
                encoding="utf-8",
            )
            (root / ".wrangler" / "cache.js").write_text(
                "\n".join(f"const c{i} = {i};" for i in range(500)) + "\n",
                encoding="utf-8",
            )
            (root / "app.js").write_text("export const ok = 1;\n", encoding="utf-8")

            proc = _run_scan("--root", str(root), "--fail-on-hard", "--json")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["files_scanned"], 1)
            self.assertEqual(report["oversized_files"], [])


class TestHtmlInlineBlockAnalysis(unittest.TestCase):
    def test_counts_inline_script_and_style_and_flags_monolith(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            style_lines = [f".s{i} {{ color: #000; }}" for i in range(160)]
            script_lines = ["function bigInlineHandler() {"] + ["  const v = 1;"] * 170 + ["}"]
            html = (
                ["<!doctype html>", "<html>", "<head>", "<style>"]
                + style_lines
                + ["</style>", "</head>", "<body>", '<script src="vendor.js"></script>', '<script type="application/ld+json">']
                + ['{"@context": "https://schema.org"}'] * 20
                + ["</script>", "<!--", "<script>"]
                + ["const ignoredComment = 1;"] * 200
                + ["</script>", "-->", '<SCRIPT type="module">']
                + script_lines
                + ["</SCRIPT>", "</body>", "</html>"]
            )
            (root / "admin.html").write_text("\n".join(html), encoding="utf-8")

            proc = _run_scan("--root", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)

            self.assertEqual(report["summary"]["inline_monolith_files"], 1)
            self.assertEqual(len(report["inline_blocks"]), 1)
            entry = report["inline_blocks"][0]
            self.assertEqual(entry["path"], "admin.html")
            self.assertEqual(entry["inline_style_lines"], 160)
            self.assertEqual(entry["inline_script_lines"], 172)
            self.assertEqual(entry["style_block_count"], 1)
            self.assertEqual(entry["script_block_count"], 1)
            self.assertTrue(entry["mixed_inline_monolith"])
            self.assertIn("oversized_inline_script", entry["flags"])
            self.assertIn("oversized_inline_style", entry["flags"])
            self.assertIn("mixed_html_css_js_monolith", entry["flags"])

            # Oversized file entry also includes inline breakdown
            ov = {f["path"]: f for f in report["oversized_files"]}["admin.html"]
            self.assertEqual(ov["inline_script_lines"], 172)
            self.assertEqual(ov["inline_style_lines"], 160)

            # Oversized JS function inside inline <script> detected with shifted HTML line number
            inline_fns = [f for f in report["oversized_functions"] if f["path"] == "admin.html"]
            self.assertEqual(len(inline_fns), 1)
            self.assertEqual(inline_fns[0]["name"], "bigInlineHandler")
            expected_start = html.index("function bigInlineHandler() {") + 1
            self.assertEqual(inline_fns[0]["start_line"], expected_start)

            # Recommendations mention extraction actions
            recs = {r["path"]: r["actions"] for r in report["recommendations"]}
            self.assertIn("extract_inline_script_to_js_module", recs["admin.html"])
            self.assertIn("extract_inline_style_to_css_file", recs["admin.html"])
            self.assertIn("split_html_css_js_monolith", recs["admin.html"])

    def test_empty_single_line_and_special_content_in_script(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = "\n".join(
                [
                    "<html><head>",
                    "<style>   </style>",
                    "<script></script>",
                    '<script type="application/json">{"a": 1}</script>',
                    '<script type="importmap">{"imports": {}}</script>',
                    "<script>const marker = '<!-- <style>nope</style>';</script>",
                    "</head><body></body></html>",
                ]
            )
            (root / "tiny.html").write_text(html, encoding="utf-8")

            proc = _run_scan("--root", str(root), "--json")
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["summary"]["inline_monolith_files"], 0)
            self.assertEqual(len(report["inline_blocks"]), 1)
            entry = report["inline_blocks"][0]
            self.assertEqual(entry["inline_script_lines"], 1)
            self.assertEqual(entry["inline_style_lines"], 0)
            self.assertEqual(entry["script_block_count"], 1)
            self.assertEqual(entry["style_block_count"], 0)
            self.assertFalse(entry["mixed_inline_monolith"])

    def test_small_html_with_oversized_inline_script_still_flagged(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            html = ["<html><body><script>"] + ["const a = 1;"] * 155 + ["</script></body></html>"]
            (root / "widget.html").write_text("\n".join(html), encoding="utf-8")

            proc = _run_scan(
                "--root",
                str(root),
                "--max-file-lines",
                "400",
                "--max-inline-script-lines",
                "150",
                "--json",
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertEqual(report["summary"]["soft_files"], 0)
            self.assertEqual(report["summary"]["inline_monolith_files"], 1)
            self.assertIn("oversized_inline_script", report["inline_blocks"][0]["flags"])
            rec_paths = {r["path"] for r in report["recommendations"]}
            self.assertIn("widget.html", rec_paths)


class TestRatchetBaselineMode(unittest.TestCase):
    def _write_lines(self, path: Path, count: int) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("\n".join(f"x_{i} = {i}" for i in range(count)) + "\n", encoding="utf-8")

    def test_write_baseline_and_ratchet_pass_shrink_and_resolve(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            baseline = Path(tmp) / "baseline.json"
            self._write_lines(root / "b_legacy.py", 1600)
            self._write_lines(root / "a_legacy.py", 1550)
            self._write_lines(root / "small.py", 50)

            write_proc = _run_scan(
                "--root",
                str(root),
                "--hard-file-lines",
                "1500",
                "--write-baseline",
                str(baseline),
                "--json",
            )
            self.assertEqual(write_proc.returncode, 0, write_proc.stdout + write_proc.stderr)
            data = json.loads(baseline.read_text(encoding="utf-8"))
            self.assertEqual(list(data.keys()), ["a_legacy.py", "b_legacy.py"])
            self.assertEqual(data, {"a_legacy.py": 1550, "b_legacy.py": 1600})

            # Same size -> grandfathered, exit 0 even with --fail-on-hard
            pass_proc = _run_scan(
                "--root",
                str(root),
                "--hard-file-lines",
                "1500",
                "--baseline",
                str(baseline),
                "--fail-on-hard",
                "--json",
            )
            self.assertEqual(pass_proc.returncode, 0, pass_proc.stdout + pass_proc.stderr)
            report = json.loads(pass_proc.stdout)
            self.assertTrue(report["ok"])
            self.assertTrue(report["ratchet"]["ok"])
            self.assertEqual(report["summary"]["ratchet_new_violations"], 0)
            self.assertEqual(report["summary"]["ratchet_grown_violations"], 0)
            self.assertEqual(report["summary"]["ratchet_grandfathered"], 2)

            # Shrink one still oversized, resolve the other below threshold
            self._write_lines(root / "b_legacy.py", 1520)
            self._write_lines(root / "a_legacy.py", 1400)
            shrink_proc = _run_scan(
                "--root",
                str(root),
                "--hard-file-lines",
                "1500",
                "--baseline",
                str(baseline),
                "--fail-on-hard",
                "--json",
            )
            self.assertEqual(shrink_proc.returncode, 0, shrink_proc.stdout + shrink_proc.stderr)
            shrink_report = json.loads(shrink_proc.stdout)
            self.assertTrue(shrink_report["ok"])
            self.assertEqual(len(shrink_report["ratchet"]["grandfathered"]), 1)
            self.assertEqual(shrink_report["ratchet"]["grandfathered"][0]["delta"], -80)
            self.assertEqual(shrink_report["ratchet"]["resolved"], ["a_legacy.py"])

    def test_ratchet_fails_on_growth_by_one_line_or_new_hard_file(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            baseline = Path(tmp) / "baseline.json"
            self._write_lines(root / "legacy.py", 1550)
            self.assertEqual(
                _run_scan("--root", str(root), "--write-baseline", str(baseline), "--json").returncode,
                0,
            )

            # Grow legacy by 1 line
            self._write_lines(root / "legacy.py", 1551)
            grow_proc = _run_scan(
                "--root",
                str(root),
                "--baseline",
                str(baseline),
                "--fail-on-hard",
                "--json",
            )
            self.assertEqual(grow_proc.returncode, 2, grow_proc.stdout + grow_proc.stderr)
            grow_report = json.loads(grow_proc.stdout)
            self.assertFalse(grow_report["ok"])
            self.assertEqual(grow_report["summary"]["ratchet_grown_violations"], 1)
            violation = grow_report["ratchet"]["ratchet_violations"][0]
            self.assertEqual(violation["path"], "legacy.py")
            self.assertEqual(violation["baseline_lines"], 1550)
            self.assertEqual(violation["current_lines"], 1551)
            self.assertEqual(violation["delta"], 1)

            # Revert legacy and add a brand-new oversized file
            self._write_lines(root / "legacy.py", 1550)
            self._write_lines(root / "new_monster.js", 1501)
            new_proc = _run_scan(
                "--root",
                str(root),
                "--baseline",
                str(baseline),
                "--fail-on-hard",
                "--json",
            )
            self.assertEqual(new_proc.returncode, 2, new_proc.stdout + new_proc.stderr)
            new_report = json.loads(new_proc.stdout)
            self.assertFalse(new_report["ok"])
            self.assertEqual(new_report["summary"]["ratchet_new_violations"], 1)
            self.assertEqual(new_report["summary"]["ratchet_grandfathered"], 1)
            self.assertEqual(new_report["ratchet"]["new_violations"][0]["path"], "new_monster.js")

    def test_baseline_fail_closed_validation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "ok.py").write_text("x = 1\n", encoding="utf-8")

            # Missing baseline
            missing = _run_scan("--root", str(root), "--baseline", str(Path(tmp) / "nope.json"), "--json")
            self.assertEqual(missing.returncode, 1)

            # Malformed JSON
            bad_json = Path(tmp) / "bad.json"
            bad_json.write_text("{not-json", encoding="utf-8")
            self.assertEqual(_run_scan("--root", str(root), "--baseline", str(bad_json), "--json").returncode, 1)

            # Non-object JSON
            arr_json = Path(tmp) / "arr.json"
            arr_json.write_text("[]", encoding="utf-8")
            self.assertEqual(_run_scan("--root", str(root), "--baseline", str(arr_json), "--json").returncode, 1)

            # Invalid value type (bool or negative)
            bad_val = Path(tmp) / "bad_val.json"
            bad_val.write_text(json.dumps({"a.py": True}), encoding="utf-8")
            self.assertEqual(_run_scan("--root", str(root), "--baseline", str(bad_val), "--json").returncode, 1)

            # Path traversal key
            bad_key = Path(tmp) / "bad_key.json"
            bad_key.write_text(json.dumps({"../escape.py": 1600}), encoding="utf-8")
            self.assertEqual(_run_scan("--root", str(root), "--baseline", str(bad_key), "--json").returncode, 1)

            # Symlink baseline
            real_base = Path(tmp) / "real.json"
            real_base.write_text("{}", encoding="utf-8")
            sym_base = Path(tmp) / "sym.json"
            os.symlink(real_base, sym_base)
            self.assertEqual(_run_scan("--root", str(root), "--baseline", str(sym_base), "--json").returncode, 1)
            self.assertEqual(_run_scan("--root", str(root), "--write-baseline", str(sym_base), "--json").returncode, 1)

            # Mutually exclusive flags
            self.assertEqual(
                _run_scan(
                    "--root",
                    str(root),
                    "--baseline",
                    str(real_base),
                    "--write-baseline",
                    str(Path(tmp) / "out.json"),
                    "--json",
                ).returncode,
                1,
            )

            # --write-baseline + --git-diff-only rejected
            self.assertEqual(
                _run_scan(
                    "--root",
                    str(root),
                    "--write-baseline",
                    str(Path(tmp) / "out.json"),
                    "--git-diff-only",
                    "--json",
                ).returncode,
                1,
            )


class TestGitDiffOnlyMode(unittest.TestCase):
    def test_scans_only_modified_and_untracked_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "repo"
            (repo / "sub").mkdir(parents=True)
            _git(repo, "init")
            # Commit a huge file that should be ignored when clean
            (repo / "huge_committed.py").write_text("\n".join("x = 1" for _ in range(1600)) + "\n", encoding="utf-8")
            (repo / "sub" / "mod.mjs").write_text("export const ok = 1;\n", encoding="utf-8")
            (repo / "to_delete.js").write_text("const d = 1;\n", encoding="utf-8")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            clean = _run_scan("--root", str(repo), "--git-diff-only", "--fail-on-hard", "--json")
            self.assertEqual(clean.returncode, 0, clean.stdout + clean.stderr)
            clean_report = json.loads(clean.stdout)
            self.assertTrue(clean_report["git_diff_only"])
            self.assertEqual(clean_report["files_scanned"], 0)

            # Modify one, add untracked HTML with spaces, delete one
            (repo / "sub" / "mod.mjs").write_text("\n".join("export const a = 1;" for _ in range(420)) + "\n", encoding="utf-8")
            (repo / "new page.html").write_text("<html><body>hi</body></html>\n", encoding="utf-8")
            (repo / "to_delete.js").unlink()

            diff_proc = _run_scan("--root", str(repo), "--git-diff-only", "--json")
            self.assertEqual(diff_proc.returncode, 0, diff_proc.stdout + diff_proc.stderr)
            diff_report = json.loads(diff_proc.stdout)
            self.assertEqual(diff_report["files_scanned"], 2)
            self.assertEqual([f["path"] for f in diff_report["oversized_files"]], ["sub/mod.mjs"])

            # Subdirectory root scoping
            sub_proc = _run_scan("--root", str(repo / "sub"), "--git-diff-only", "--json")
            self.assertEqual(sub_proc.returncode, 0, sub_proc.stdout + sub_proc.stderr)
            sub_report = json.loads(sub_proc.stdout)
            self.assertEqual(sub_report["files_scanned"], 1)
            self.assertEqual([f["path"] for f in sub_report["oversized_files"]], ["mod.mjs"])

    def test_git_diff_only_outside_repo_fails_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            proc = _run_scan("--root", str(tmp), "--git-diff-only", "--json")
            self.assertEqual(proc.returncode, 1)
            report = json.loads(proc.stdout)
            self.assertFalse(report["ok"])


class TestDocsAndTextOutput(unittest.TestCase):
    def test_skill_md_concise_and_clean(self) -> None:
        text = SKILL_MD.read_text(encoding="utf-8")
        lines = text.splitlines()
        self.assertLessEqual(len(lines), 40)
        self.assertEqual(lines[0].strip(), "---")
        self.assertNotIn("/Users/", text)
        self.assertIn("--baseline", text)
        self.assertIn("--write-baseline", text)
        self.assertIn("--git-diff-only", text)
        self.assertIn(".html", text)

    def test_plain_text_output_and_invalid_root(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            (root / "a.html").write_text(
                "<html><body><script>\n" + "\n".join("const a = 1;" for _ in range(160)) + "\n</script></body></html>\n",
                encoding="utf-8",
            )
            baseline = Path(tmp) / "base.json"
            baseline.write_text("{}", encoding="utf-8")
            proc = _run_scan("--root", str(root), "--baseline", str(baseline))
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("code-bloat-scan:", proc.stdout)
            self.assertIn("a.html", proc.stdout)

            bad_root = _run_scan("--root", str(Path(tmp) / "missing"), "--json")
            self.assertEqual(bad_root.returncode, 1)


class TestDirectInProcessCoverage(unittest.TestCase):
    """Exercise scanner functions in-process for deterministic coverage measurement."""

    def _capture_main(self, argv: list[str]) -> tuple[int, str, str]:
        out = io.StringIO()
        err = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            code = SCANNER.main(argv)
        return code, out.getvalue(), err.getvalue()

    def test_end_to_end_cli_branches_and_languages(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "repo"
            root.mkdir()
            # Python file with SyntaxError (handled gracefully) + mixed layers + oversized fn
            py_lines = [
                "import os",
                "import sqlite3",
                "import requests",
                "import tkinter",
                "def big_py():",
            ] + ["    v = 1"] * 85
            (root / "mixed.py").write_text("\n".join(py_lines) + "\n", encoding="utf-8")
            (root / "broken.py").write_text("def oops(:\n", encoding="utf-8")

            # Go file with import block
            go_lines = [
                "package main",
                "import (",
                '    "os"',
                '    "net/http"',
                '    "database/sql"',
                ")",
                "func main() {}",
            ]
            (root / "main.go").write_text("\n".join(go_lines) + "\n", encoding="utf-8")

            # JS with comments, strings containing braces, and oversized function
            js_lines = [
                "/* block comment { }",
                "   continues */",
                "export function bigJs() {",
                '  const s = "string with { and } and \\"quote\\"";',
                "  // line comment { }",
            ] + ["  const n = 1;"] * 82 + ["}"]
            (root / "app.js").write_text("\n".join(js_lines) + "\n", encoding="utf-8")

            # HTML with comments, unclosed tag, self-closing script, inline blocks, oversized JS fn
            html_lines = [
                "<html><head><style>",
                ".a { color: red; }",
                "</style></head><body>",
                "<!-- skipped comment -->",
                '<script src="ext.js" />',
                '<script src="ext2.js"></script>',
                '<script type="application/json">{"k": 1}</script>',
                '<script type="module">',
                "function hugeInline() {",
            ] + ["  const a = 1;"] * 82 + [
                "}",
                "</script>",
                "<script></script>",
                "<style>  </style>",
                "</body></html>",
            ]
            (root / "page.html").write_text("\n".join(html_lines) + "\n", encoding="utf-8")

            # Symlinked source file inside root must be ignored
            outside = Path(tmp) / "outside.py"
            outside.write_text("\n".join("z = 1" for _ in range(2000)), encoding="utf-8")
            os.symlink(outside, root / "linked.py")

            # Write hard oversized file for baseline flow
            (root / "big.css").write_text("\n".join(f".c{i}{{}}" for i in range(1520)) + "\n", encoding="utf-8")

            baseline = Path(tmp) / "baseline.json"
            rc, out, _ = self._capture_main(
                [
                    "--root", str(root),
                    "--max-file-lines", "400",
                    "--hard-file-lines", "1500",
                    "--max-fn-lines", "80",
                    "--max-inline-script-lines", "50",
                    "--max-inline-style-lines", "0",
                    "--write-baseline", str(baseline),
                    "--json",
                ]
            )
            self.assertEqual(rc, 0)
            rep = json.loads(out)
            self.assertEqual(rep["baseline_written"]["entries"], 1)
            self.assertEqual(rep["summary"]["mixed_concern_files"], 2)
            self.assertGreaterEqual(rep["summary"]["oversized_functions"], 3)
            self.assertEqual(rep["summary"]["inline_monolith_files"], 1)

            # Plain text output with baseline (pass)
            rc, out, _ = self._capture_main(
                ["--root", str(root), "--baseline", str(baseline), "--fail-on-hard"]
            )
            self.assertEqual(rc, 0)
            self.assertIn("ratchet:", out)

            # Grow big.css -> ratchet exit 2
            (root / "big.css").write_text("\n".join(f".c{i}{{}}" for i in range(1525)) + "\n", encoding="utf-8")
            rc, out, _ = self._capture_main(
                ["--root", str(root), "--baseline", str(baseline), "--fail-on-hard", "--json"]
            )
            self.assertEqual(rc, 2)
            self.assertEqual(json.loads(out)["summary"]["ratchet_grown_violations"], 1)

            # Hard fail without baseline -> exit 2
            rc, _, _ = self._capture_main(["--root", str(root), "--fail-on-hard", "--json"])
            self.assertEqual(rc, 2)

            # Fail-closed error paths
            self.assertEqual(self._capture_main(["--root", str(Path(tmp) / "missing")])[0], 1)
            self.assertEqual(
                self._capture_main(["--root", str(root), "--baseline", str(baseline), "--write-baseline", str(baseline), "--json"])[0],
                1,
            )
            self.assertEqual(
                self._capture_main(["--root", str(root), "--write-baseline", str(root), "--json"])[0],
                1,
            )
            self.assertEqual(
                self._capture_main(["--root", str(root), "--write-baseline", str(Path(tmp) / "no_dir" / "b.json"), "--json"])[0],
                1,
            )
            self.assertEqual(
                self._capture_main(["--root", str(root), "--baseline", str(root), "--json"])[0],
                1,
            )
            sym = Path(tmp) / "sym.json"
            os.symlink(baseline, sym)
            self.assertEqual(self._capture_main(["--root", str(root), "--baseline", str(sym), "--json"])[0], 1)
            self.assertEqual(
                self._capture_main(["--root", str(root), "--write-baseline", str(Path(tmp) / "b2.json"), "--git-diff-only", "--json"])[0],
                1,
            )
            self.assertEqual(self._capture_main(["--root", str(tmp), "--git-diff-only", "--json"])[0], 1)

            # Git diff mode in-process (including rename and ignored dir)
            git_repo = Path(tmp) / "grepo"
            (git_repo / "node_modules").mkdir(parents=True)
            _git(git_repo, "init")
            (git_repo / "old.mjs").write_text("export const a = 1;\n", encoding="utf-8")
            (git_repo / "node_modules" / "skip.js").write_text("const s = 1;\n", encoding="utf-8")
            _git(git_repo, "add", ".")
            _git(git_repo, "commit", "-m", "init")
            _git(git_repo, "mv", "old.mjs", "new.mjs")
            (git_repo / "notes.txt").write_text("ignored\n", encoding="utf-8")
            rc, out, _ = self._capture_main(["--root", str(git_repo), "--git-diff-only", "--json"])
            self.assertEqual(rc, 0)
            self.assertEqual(json.loads(out)["files_scanned"], 1)

    def test_html_edge_cases_and_baseline_validation_helpers(self) -> None:
        # Unclosed comment, unclosed opening tag, unclosed closing tag
        self.assertEqual(SCANNER._extract_html_inline_blocks("<!-- open")["inline_script_lines"], 0)
        self.assertEqual(SCANNER._extract_html_inline_blocks("<script src='x'")["inline_script_lines"], 0)
        self.assertEqual(SCANNER._extract_html_inline_blocks("<script>var x = 1;")["inline_script_lines"], 0)
        self.assertEqual(SCANNER._extract_html_inline_blocks("<script>x = 1;</script>")["inline_script_lines"], 1)
        self.assertEqual(SCANNER._find_tag_end('foo="bar', 0), -1)

        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "bad.json"
            bad.write_text("{", encoding="utf-8")
            with self.assertRaises(ValueError):
                SCANNER._load_baseline(bad)
            bad.write_text("[]", encoding="utf-8")
            with self.assertRaises(ValueError):
                SCANNER._load_baseline(bad)
            bad.write_text(json.dumps({"../x.py": 10}), encoding="utf-8")
            with self.assertRaises(ValueError):
                SCANNER._load_baseline(bad)
            bad.write_text(json.dumps({"x.py": 0}), encoding="utf-8")
            with self.assertRaises(ValueError):
                SCANNER._load_baseline(bad)
            with self.assertRaises(ValueError):
                SCANNER._load_baseline(Path(tmp) / "missing.json")


class TestSecurityHardening(unittest.TestCase):
    def test_func_patterns_no_quadratic_backtracking(self) -> None:
        adversarial = " " * 2000 + "foo()"
        for ext in (".ts", ".tsx", ".js", ".mjs", ".cjs", ".java"):
            for pat in SCANNER.FUNC_PATTERNS[ext]:
                t0 = time.perf_counter()
                pat.search(adversarial)
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                self.assertLess(elapsed_ms, 10.0, f"{ext} pattern {pat.pattern!r} took {elapsed_ms:.2f}ms")

        # Sanity-check positive matches remain intact after regex hardening
        self.assertIsNotNone(SCANNER.FUNC_PATTERNS[".ts"][2].search("  public async renderView(x: number): void {"))
        self.assertIsNotNone(SCANNER.FUNC_PATTERNS[".js"][2].search("  static async run() {"))
        self.assertIsNotNone(SCANNER.FUNC_PATTERNS[".java"][0].search("  public static void main(String[] args) {"))

    def test_root_null_byte_symlink_and_non_dir_fail_closed(self) -> None:
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            rc = SCANNER.main(["--root", "bad\x00path", "--json"])
        self.assertEqual(rc, 1)
        self.assertFalse(json.loads(out.getvalue())["ok"])

        with tempfile.TemporaryDirectory() as tmp:
            real_dir = Path(tmp) / "real"
            real_dir.mkdir()
            (real_dir / "ok.js").write_text("export const x = 1;\n", encoding="utf-8")
            link_dir = Path(tmp) / "link_root"
            os.symlink(real_dir, link_dir)

            sym_proc = _run_scan("--root", str(link_dir), "--json")
            self.assertEqual(sym_proc.returncode, 1, sym_proc.stdout + sym_proc.stderr)
            sym_rep = json.loads(sym_proc.stdout)
            self.assertFalse(sym_rep["ok"])
            self.assertIn("symlink", sym_rep["error"].lower())

            reg_file = Path(tmp) / "file.js"
            reg_file.write_text("const a = 1;\n", encoding="utf-8")
            file_proc = _run_scan("--root", str(reg_file), "--json")
            self.assertEqual(file_proc.returncode, 1, file_proc.stdout + file_proc.stderr)
            self.assertFalse(json.loads(file_proc.stdout)["ok"])

    def test_write_baseline_atomic_and_rejects_symlink_and_cleans_temp(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            target = d / "baseline.json"

            # Atomic write uses os.replace and leaves no stray temp files
            with mock.patch.object(SCANNER.os, "replace", wraps=os.replace) as spy_replace:
                SCANNER._write_baseline(target, {"b.js": 2000, "a.js": 1600})
                self.assertEqual(spy_replace.call_count, 1)
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["baseline.json"])
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a.js": 1600, "b.js": 2000})

            # Failed os.replace preserves previous file and cleans up temp file
            with mock.patch.object(SCANNER.os, "replace", side_effect=OSError("disk full")):
                with self.assertRaises(ValueError):
                    SCANNER._write_baseline(target, {"c.js": 3000})
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["baseline.json"])
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a.js": 1600, "b.js": 2000})

            # Symlink target rejected without writing or leaving temp files
            sym = d / "sym_baseline.json"
            os.symlink(target, sym)
            with self.assertRaises(ValueError):
                SCANNER._write_baseline(sym, {"z.js": 9999})
            self.assertEqual(sorted(p.name for p in d.iterdir()), ["baseline.json", "sym_baseline.json"])
            self.assertEqual(json.loads(target.read_text(encoding="utf-8")), {"a.js": 1600, "b.js": 2000})

    def test_git_diff_only_skips_symlink_intermediate_dirs(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            outside = Path(tmp) / "outside"
            outside.mkdir()
            (outside / "secret.js").write_text("const s = 1;\n", encoding="utf-8")

            repo = Path(tmp) / "repo"
            (repo / "real_sub").mkdir(parents=True)
            _git(repo, "init")
            (repo / "real_sub" / "ok.js").write_text("export const ok = 1;\n", encoding="utf-8")
            os.symlink(repo / "real_sub", repo / "inner_link")
            os.symlink(outside, repo / "escape_link")
            _git(repo, "add", ".")
            _git(repo, "commit", "-m", "init")

            fake_status = (
                "?? inner_link/ok.js\0"
                "?? escape_link/secret.js\0"
                "?? real_sub/new.js\0"
            )
            (repo / "real_sub" / "new.js").write_text("export const n = 2;\n", encoding="utf-8")
            repo_resolved = repo.resolve()
            real_run = subprocess.run

            def _fake_run(cmd, *args, **kwargs):
                if "status" in cmd:
                    return subprocess.CompletedProcess(cmd, 0, stdout=fake_status, stderr="")
                return real_run(cmd, *args, **kwargs)

            with mock.patch.object(SCANNER.subprocess, "run", side_effect=_fake_run):
                files = SCANNER._collect_git_diff_files(repo_resolved, {".js"}, set(SCANNER.DEFAULT_IGNORE_DIRS))
            self.assertEqual([p.relative_to(repo_resolved).as_posix() for p in files], ["real_sub/new.js"])


if __name__ == "__main__":
    unittest.main()
