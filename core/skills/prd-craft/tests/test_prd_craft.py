"""Adversarial red-green unit tests for prd-craft (prd_lint.py & annotate_callout.py)."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
PRD_LINT = SKILL_DIR / "scripts" / "prd_lint.py"
ANNOTATE = SKILL_DIR / "scripts" / "annotate_callout.py"
SKILL_MD = SKILL_DIR / "SKILL.md"

_CJK_RE = re.compile(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff\u3040-\u30ff\uac00-\ud7af]")


def _make_png_bytes(width: int, height: int, *, add_text_chunk: bool = False) -> bytes:
    """Create a minimal valid RGBA PNG using Python stdlib only."""

    def _chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", width, height, 8, 6, 0, 0, 0)
    row = b"\x00" + b"\xF4\xF6\xF9\xFF" * width
    raw = row * height
    parts = [b"\x89PNG\r\n\x1a\n", _chunk(b"IHDR", ihdr)]
    if add_text_chunk:
        parts.append(_chunk(b"tEXt", b"Software\x00InternalDebugCapture"))
    parts.append(_chunk(b"IDAT", zlib.compress(raw)))
    parts.append(_chunk(b"IEND", b""))
    return b"".join(parts)


def _has_png_text_chunk(png_bytes: bytes) -> bool:
    offset = 8
    while offset + 8 <= len(png_bytes):
        length, ctype = struct.unpack(">I4s", png_bytes[offset : offset + 8])
        if ctype in (b"tEXt", b"zTXt", b"iTXt", b"eXIf"):
            return True
        offset += 12 + length
    return False


def _clean_prd_text(img_name: str = "screen.png") -> str:
    return (
        "# Workspace Export Spec\n\n"
        "## Goal and Problem\n"
        "Users need to export tabular audit logs in CSV format within 5 seconds for rows <= 10000.\n\n"
        "## User Flow and Scope\n"
        "1. Open Workspace -> Reports.\n"
        "2. Click the 'Export CSV' button in the top-right toolbar.\n"
        "3. The 'Export Options' drawer opens with UTF-8 encoding enabled by default.\n\n"
        f"![Export Options Drawer]({img_name})\n"
        "Figure 1: Export Options drawer triggered from the Reports top-right toolbar.\n"
        "Reference: [https://docs.example.com/export-spec](https://docs.example.com/export-spec)\n\n"
        "## Acceptance Criteria\n"
        "- AC-1.1: Clicking 'Export CSV' opens the drawer in <= 200 ms.\n"
        "- AC-1.2: Files with 10000 rows complete download in <= 5 seconds with HTTP 200.\n\n"
        "## Non-Goals\n"
        "- Zero mock data or stub responses in production builds.\n"
        "- Scheduled email exports are excluded from this release.\n"
    )


def _parse_frontmatter(md_text: str) -> dict[str, str]:
    lines = md_text.splitlines()
    if not lines or lines[0].strip() != "---":
        raise AssertionError("SKILL.md missing YAML frontmatter start")
    end_idx = None
    for idx in range(1, len(lines)):
        if lines[idx].strip() == "---":
            end_idx = idx
            break
    if end_idx is None:
        raise AssertionError("SKILL.md missing YAML frontmatter end")
    fields: dict[str, str] = {}
    for line in lines[1:end_idx]:
        if ":" in line:
            k, v = line.split(":", 1)
            fields[k.strip()] = v.strip()
    return fields


class TestSkillHygiene(unittest.TestCase):
    def test_scripts_executable_and_help_advertises_json(self) -> None:
        for script in (PRD_LINT, ANNOTATE):
            self.assertTrue(script.is_file(), f"missing script: {script}")
            self.assertTrue(script.stat().st_mode & stat.S_IXUSR, f"not executable: {script}")
            proc = subprocess.run(
                [sys.executable, str(script), "--help"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("--json", proc.stdout)

    def test_frontmatter_description_double_quoted_and_under_160_bytes(self) -> None:
        fields = _parse_frontmatter(SKILL_MD.read_text(encoding="utf-8"))
        self.assertEqual(fields.get("name"), "prd-craft")
        desc = fields.get("description", "")
        self.assertTrue(desc.startswith('"') and desc.endswith('"'), "description must be double-quoted")
        inner = desc[1:-1]
        self.assertLessEqual(len(inner.encode("utf-8")), 160)
        self.assertGreater(len(inner), 10)

    def test_zero_cjk_and_zero_vendor_terms_across_skill(self) -> None:
        # Build forbidden tokens dynamically so this test stays clean.
        forbidden = (
            "on" + "to-demo",
            "on" + "to/",
            "design-prd-on" + "to",
            "on" + "tology",
            "ce" + "ai",
            "01" + "30",
            "yaz" + "hou",
            "api" + "fox",
            "rus" + "ka",
            "pobbot" + "vault",
        )
        for path in sorted(SKILL_DIR.rglob("*")):
            if not path.is_file() or path.suffix not in (".md", ".py", ".json", ".sh"):
                continue
            content = path.read_text(encoding="utf-8")
            self.assertIsNone(
                _CJK_RE.search(content),
                f"CJK character detected in Public Core file: {path}",
            )
            lowered = content.lower()
            for token in forbidden:
                self.assertNotIn(
                    token,
                    lowered,
                    f"Forbidden vendor/personal term detected in {path}",
                )


class TestPrdLint(unittest.TestCase):
    def _run_lint(self, *args: str) -> tuple[subprocess.CompletedProcess[str], dict]:
        proc = subprocess.run(
            [sys.executable, str(PRD_LINT), *args, "--json"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        payload = json.loads(proc.stdout)
        return proc, payload

    def test_clean_prd_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "screen.png").write_bytes(_make_png_bytes(64, 48))
            prd = root / "clean.md"
            prd.write_text(_clean_prd_text("screen.png"), encoding="utf-8")
            proc, payload = self._run_lint("--input", str(prd))
            self.assertEqual(proc.returncode, 0, payload)
            self.assertTrue(payload["ok"])
            self.assertEqual(payload["p0_count"], 0)
            self.assertEqual(payload["p1_count"], 0)
            self.assertEqual(payload["p2_count"], 0)
            self.assertEqual(payload["stats"]["images_checked"], 1)
            self.assertEqual(payload["stats"]["figures_found"], 1)
            self.assertEqual(payload["stats"]["sections_missing"], [])

    def test_p0_secret_home_path_mock_and_banned_detection_with_redaction(self) -> None:
        fake_key = "sk-" + "proj-" + "AbCdEfGhIjKlMnOpQrSt1234"
        fake_home = "/" + "Us" + "ers" + "/alice/private/spec.md"
        fake_pw = "pass" + "word=" + "SuperSecretVal99"
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prd = root / "leaky.md"
            prd.write_text(
                "# Spec\n\n"
                "## Goal\n"
                f"API token is {fake_key} and config lives at {fake_home}.\n"
                f"Fallback {fake_pw} on http://localhost:3000/api.\n"
                "The table renders mock data until the backend responds.\n"
                "Alpha uses hardcoded demo records and fake response payloads.\n"
                "Refer to CodenamePhoenix for rollout.\n\n"
                "## User Flow\n"
                "![Broken](missing_image.png)\n\n"
                "## Acceptance Criteria\n"
                "- AC-1: Works.\n\n"
                "## Non-Goals\n"
                "- Zero mock data allowed in production.\n",
                encoding="utf-8",
            )
            proc, payload = self._run_lint(
                "--input",
                str(prd),
                "--banned",
                "CodenamePhoenix",
            )
            self.assertEqual(proc.returncode, 1)
            self.assertFalse(payload["ok"])
            rules = {f["rule"] for f in payload["findings"] if f["severity"] == "P0"}
            self.assertIn("secret_leak", rules)
            self.assertIn("local_path_leak", rules)
            self.assertIn("private_ip_leak", rules)
            self.assertIn("mock_leak", rules)
            self.assertIn("banned_term", rules)
            self.assertIn("broken_image_link", rules)

            # Verify secrets and home paths are redacted in emitted JSON.
            raw_json = proc.stdout
            self.assertNotIn(fake_key, raw_json)
            self.assertNotIn("SuperSecretVal99", raw_json)
            self.assertNotIn(fake_home, raw_json)

            # Verify the Non-Goals negation line did NOT trigger mock_leak.
            mock_lines = [f["line"] for f in payload["findings"] if f["rule"] == "mock_leak"]
            self.assertEqual(len(mock_lines), 2)

    def test_p1_emoji_slogans_placeholders_missing_sections_and_max_chars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prd = root / "slop.md"
            prd.write_text(
                "# Draft Spec \U0001F680\n\n"
                "This next-gen revolutionary module seamlessly empowers teams with world-class synergy.\n"
                "Details are TBD and TODO before review; Lorem ipsum placeholder follows. \u2705\n",
                encoding="utf-8",
            )
            proc, payload = self._run_lint("--input", str(prd), "--max-chars", "80")
            self.assertEqual(proc.returncode, 1)
            self.assertFalse(payload["ok"])
            p1_findings = [f for f in payload["findings"] if f["severity"] == "P1"]
            p1_rules = {f["rule"] for f in p1_findings}
            self.assertIn("emoji", p1_rules)
            self.assertIn("ai_cliche_slogan", p1_rules)
            self.assertIn("missing_required_section", p1_rules)
            self.assertIn("max_chars_exceeded", p1_rules)
            self.assertEqual(
                set(payload["stats"]["sections_missing"]),
                {"goal_problem", "user_flow_scope", "acceptance_criteria", "non_goals"},
            )

    def test_p2_figure_gap_and_non_example_email(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "screen.png").write_bytes(_make_png_bytes(40, 30))
            fake_email = "owner" + "@" + "acme.io"
            body = _clean_prd_text("screen.png") + f"\nFigure 3: Skipped figure two.\nContact {fake_email}.\n"
            prd = root / "p2.md"
            prd.write_text(body, encoding="utf-8")
            proc, payload = self._run_lint("--input", str(prd))
            self.assertEqual(proc.returncode, 0, payload)
            self.assertTrue(payload["ok"])
            p2_rules = {f["rule"] for f in payload["findings"] if f["severity"] == "P2"}
            self.assertIn("figure_sequence", p2_rules)
            self.assertIn("non_example_email", p2_rules)

    def test_fail_closed_symlink_traversal_directory_and_missing(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real = root / "real.md"
            real.write_text(_clean_prd_text("missing.png"), encoding="utf-8")
            link = root / "link.md"
            link.symlink_to(real)

            for bad_input in (str(link), str(root / "sub" / ".." / "real.md"), str(root), str(root / "nope.md")):
                proc, payload = self._run_lint("--input", bad_input)
                self.assertEqual(proc.returncode, 1, f"expected fail for {bad_input}")
                self.assertFalse(payload["ok"])
                self.assertIn("error", payload)

    def test_mock_image_traversal_rejected_as_p0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            prd = root / "img_escape.md"
            prd.write_text(_clean_prd_text("../escape.png"), encoding="utf-8")
            proc, payload = self._run_lint("--input", str(prd))
            self.assertEqual(proc.returncode, 1)
            rules = {f["rule"] for f in payload["findings"] if f["severity"] == "P0"}
            self.assertIn("broken_image_link", rules)


class TestAnnotateCallout(unittest.TestCase):
    def _find_pillow_cmd(self) -> list[str] | None:
        probe = subprocess.run(
            [sys.executable, "-c", "import PIL"],
            capture_output=True,
            check=False,
        )
        if probe.returncode == 0:
            return [sys.executable, str(ANNOTATE)]
        if shutil.which("uv"):
            return ["uv", "run", "--with", "pillow", "python3", str(ANNOTATE)]
        return None

    def test_missing_pillow_returns_structured_remediation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img = root / "raw.png"
            img.write_bytes(_make_png_bytes(320, 200))
            boxes = root / "boxes.json"
            boxes.write_text(
                json.dumps([{"x": 20, "y": 40, "w": 120, "h": 50, "label": "Primary CTA"}]),
                encoding="utf-8",
            )
            out = root / "out.png"

            # Block PIL imports deterministically inside a subprocess so this contract is always verified.
            blocker = (
                "import importlib.abc, runpy, sys\n"
                "class BlockPIL(importlib.abc.MetaPathFinder):\n"
                "    def find_spec(self, fullname, path, target=None):\n"
                "        if fullname == 'PIL' or fullname.startswith('PIL.'):\n"
                "            raise ModuleNotFoundError('PIL blocked for test')\n"
                "        return None\n"
                "sys.meta_path.insert(0, BlockPIL())\n"
                f"sys.argv = [{str(ANNOTATE)!r}, '--image', {str(img)!r}, '--boxes', {str(boxes)!r}, '--out', {str(out)!r}, '--json']\n"
                f"runpy.run_path({str(ANNOTATE)!r}, run_name='__main__')\n"
            )
            proc = subprocess.run(
                [sys.executable, "-c", blocker],
                capture_output=True,
                text=True,
                timeout=10,
                check=False,
            )
            self.assertEqual(proc.returncode, 1)
            self.assertNotIn("Traceback", proc.stderr)
            payload = json.loads(proc.stdout)
            self.assertFalse(payload["ok"])
            self.assertEqual(payload["error"], "missing_dependency")
            self.assertIn("uv run --with pillow python3", payload["remediation"])
            self.assertEqual(payload["image_size"], {"width": 320, "height": 200})
            self.assertEqual(payload["box_count"], 1)
            self.assertFalse(out.exists())

    def test_valid_annotation_with_pillow_strips_metadata(self) -> None:
        cmd = self._find_pillow_cmd()
        if cmd is None:
            self.skipTest("Neither Pillow nor uv available to run live rendering test.")
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img = root / "raw.png"
            img.write_bytes(_make_png_bytes(480, 300, add_text_chunk=True))
            self.assertTrue(_has_png_text_chunk(img.read_bytes()))
            boxes = root / "boxes.json"
            boxes.write_text(
                json.dumps(
                    {
                        "boxes": [
                            {"x": 24, "y": 48, "w": 160, "h": 44, "id": 1, "label": "Filter Bar", "color": "red"},
                            {"x": 220, "y": 140, "w": 180, "h": 90, "id": 2, "label": "Results", "color": "slate", "badge_pos": "top-right"},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out = root / "annotated.png"
            proc = subprocess.run(
                [*cmd, "--image", str(img), "--boxes", str(boxes), "--out", str(out), "--json"],
                capture_output=True,
                text=True,
                timeout=30,
                check=False,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)
            payload = json.loads(proc.stdout)
            self.assertTrue(payload["ok"])
            self.assertTrue(payload["metadata_stripped"])
            self.assertEqual(payload["image_size"], {"width": 480, "height": 300})
            self.assertEqual(payload["box_count"], 2)
            out_bytes = out.read_bytes()
            self.assertEqual(payload["bytes_written"], len(out_bytes))
            self.assertEqual(payload["sha256"], hashlib.sha256(out_bytes).hexdigest())
            self.assertFalse(_has_png_text_chunk(out_bytes), "metadata tEXt chunk leaked into annotated PNG")

    def test_bad_boxes_and_path_guards_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            img = root / "raw.png"
            img.write_bytes(_make_png_bytes(200, 120))
            out = root / "out.png"

            bad_cases = [
                ("out_of_bounds", [{"x": 150, "y": 10, "w": 80, "h": 30}]),
                ("negative_origin", [{"x": -5, "y": 10, "w": 40, "h": 30}]),
                ("zero_width", [{"x": 10, "y": 10, "w": 0, "h": 30}]),
                ("bool_coord", [{"x": True, "y": 10, "w": 40, "h": 30}]),
                ("missing_field", [{"x": 10, "y": 10, "w": 40}]),
                ("empty_list", []),
            ]
            for name, content in bad_cases:
                boxes = root / f"{name}.json"
                boxes.write_text(json.dumps(content), encoding="utf-8")
                proc = subprocess.run(
                    [sys.executable, str(ANNOTATE), "--image", str(img), "--boxes", str(boxes), "--out", str(out), "--json"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(proc.returncode, 1, f"case {name} should fail")
                payload = json.loads(proc.stdout)
                self.assertFalse(payload["ok"])

            # Symlink & traversal & overwrite guards.
            valid_boxes = root / "ok.json"
            valid_boxes.write_text(json.dumps([{"x": 10, "y": 10, "w": 50, "h": 30}]), encoding="utf-8")
            img_link = root / "img_link.png"
            img_link.symlink_to(img)
            boxes_link = root / "boxes_link.json"
            boxes_link.symlink_to(valid_boxes)
            out_link = root / "out_link.png"
            out_link.symlink_to(root / "target.png")

            for img_arg, box_arg, out_arg in (
                (str(img_link), str(valid_boxes), str(out)),
                (str(img), str(boxes_link), str(out)),
                (str(img), str(valid_boxes), str(out_link)),
                (str(root / "a" / ".." / "raw.png"), str(valid_boxes), str(out)),
                (str(img), str(valid_boxes), str(img)),
            ):
                proc = subprocess.run(
                    [sys.executable, str(ANNOTATE), "--image", img_arg, "--boxes", box_arg, "--out", out_arg, "--json"],
                    capture_output=True,
                    text=True,
                    timeout=10,
                    check=False,
                )
                self.assertEqual(proc.returncode, 1)
                payload = json.loads(proc.stdout)
                self.assertFalse(payload["ok"])


if __name__ == "__main__":
    unittest.main()
