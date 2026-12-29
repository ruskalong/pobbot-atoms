"""Adversarial red-green unit tests for slides-craft (preflight, pptx builder, Gate A-D auditor)."""

from __future__ import annotations

import hashlib
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zipfile
import zlib
from pathlib import Path

SKILL_DIR = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = SKILL_DIR / "scripts"
PREFLIGHT_SCRIPT = SCRIPTS_DIR / "slides_preflight.py"
BUILD_SCRIPT = SCRIPTS_DIR / "slides_build_pptx.py"
AUDIT_SCRIPT = SCRIPTS_DIR / "slides_audit.py"
TOKENS_PATH = SCRIPTS_DIR / "slides_tokens.json"


def _make_png(
    path: Path,
    width: int,
    height: int,
    *,
    rgba: bool = True,
    corner_rgba: tuple[int, int, int, int] = (0, 0, 0, 0),
    dpi: int | None = 192,
) -> Path:
    """Create a valid minimal PNG with optional alpha channel and pHYs DPI metadata."""

    def chunk(ctype: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(ctype + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + ctype + data + struct.pack(">I", crc)

    color_type = 6 if rgba else 2
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    px = bytes(corner_rgba[:4] if rgba else corner_rgba[:3])
    row = b"\x00" + (px * width)
    raw = row * height
    idat = zlib.compress(raw, level=1)

    parts = [b"\x89PNG\r\n\x1a\n", chunk(b"IHDR", ihdr)]
    if dpi is not None:
        ppm = int(round(dpi / 0.0254))
        parts.append(chunk(b"pHYs", struct.pack(">IIB", ppm, ppm, 1)))
    parts.append(chunk(b"IDAT", idat))
    parts.append(chunk(b"IEND", b""))
    path.write_bytes(b"".join(parts))
    return path


def _run_cli(script: Path, args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(script), *args],
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )


def _sample_clean_spec(image_path: str | None = None) -> dict:
    slides = [
        {
            "layout": "cover",
            "kicker": "Quarterly Strategy Review",
            "title": "Platform Reliability Reached 99.98% Availability",
            "subtitle": "Executive architecture and operational efficiency update",
            "meta": "Prepared by Platform Engineering | Q4",
        },
        {
            "layout": "section",
            "kicker": "01",
            "title": "Operational Performance & Unit Economics",
            "subtitle": "Measured improvements across latency, throughput, and unit cost",
        },
        {
            "layout": "metrics",
            "title": "Core SLA and Efficiency Targets Exceeded Across All Regions",
            "subtitle": "Rolling 90-day production telemetry",
            "cards": [
                {"label": "Availability", "value": "99.98%", "detail": "+0.12pp vs prior quarter"},
                {"label": "P95 Latency", "value": "42 ms", "detail": "Down 28% after cache tiering"},
                {"label": "Unit Cost", "value": "-19%", "detail": "Autoscaling right-sizing"},
            ],
            "bullets": [
                "Zero severity-one outages during peak traffic windows.",
                "Regional failover drills completed under 90 seconds.",
            ],
        },
        {
            "layout": "two_column",
            "title": "Unified Gateway Simplifies Multi-Region Operations",
            "left": {
                "heading": "Prior Architecture",
                "bullets": [
                    "Per-region routing policies maintained manually.",
                    "Duplicate observability pipelines increased spend.",
                ],
            },
            "right": {
                "heading": "Target Architecture",
                "bullets": [
                    "Declarative control plane synced across regions.",
                    "Single telemetry schema with deterministic alerts.",
                ],
            },
        },
        {
            "layout": "visual_insight",
            "title": "Throughput Scales Linearly Under Load Testing",
            "insight_heading": "Key Findings",
            "bullets": [
                "Saturation headroom remains above 2.4x peak demand.",
                "Memory footprint stabilized after streaming refactor.",
            ],
        },
        {
            "layout": "summary",
            "title": "Three Execution Priorities for Next Quarter",
            "items": [
                {"title": "Roll out automated canary gates", "detail": "All Tier-1 services", "owner": "SRE"},
                {"title": "Complete storage tier migration", "detail": "Target 15% savings", "owner": "Infra"},
                {"title": "Publish customer reliability dashboard", "detail": "Real-time SLA view", "owner": "Product"},
            ],
            "takeaway": "Decision requested: Approve Q1 reliability budget allocation.",
        },
    ]
    if image_path:
        slides[4]["image"] = image_path
    return {"title": "Executive Reliability Deck", "slides": slides}


class TestSlidesCraftToolbelt(unittest.TestCase):
    def test_scripts_executable_help_json_and_tokens_schema(self) -> None:
        self.assertTrue(TOKENS_PATH.is_file(), "slides_tokens.json must exist")
        tokens = json.loads(TOKENS_PATH.read_text(encoding="utf-8"))
        self.assertEqual(tokens["canvas"]["aspect_ratio"], "16:9")
        self.assertEqual(tokens["typography"]["min_body_pt"], 10.5)
        self.assertEqual(tokens["typography"]["min_primary_pt"], 12.0)
        self.assertEqual(tokens["typography"]["hard_min_pt"], 9.5)
        self.assertIn("setting.svg", tokens["hygiene"]["forbidden_icon_fallbacks"])

        for script in (PREFLIGHT_SCRIPT, BUILD_SCRIPT, AUDIT_SCRIPT):
            self.assertTrue(script.is_file(), f"missing script: {script}")
            self.assertTrue(script.stat().st_mode & stat.S_IXUSR, f"not executable: {script.name}")
            proc = _run_cli(script, ["--help"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIn("--json", proc.stdout)

    def test_build_preflight_and_audit_clean_pptx_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            assets_dir = root / "assets"
            shots_dir = root / "shots"
            assets_dir.mkdir()
            shots_dir.mkdir()

            chart_png = _make_png(assets_dir / "throughput_2x.png", 1000, 600, rgba=True, corner_rgba=(0, 0, 0, 0), dpi=192)
            spec_path = root / "deck_spec.json"
            spec_path.write_text(json.dumps(_sample_clean_spec(str(chart_png))), encoding="utf-8")
            out_pptx = root / "executive.pptx"

            # 1. Build 16:9 PPTX
            bproc = _run_cli(BUILD_SCRIPT, ["--spec", str(spec_path), "--out", str(out_pptx), "--json"])
            self.assertEqual(bproc.returncode, 0, bproc.stdout + bproc.stderr)
            bdata = json.loads(bproc.stdout)
            self.assertTrue(bdata["ok"])
            self.assertEqual(bdata["slide_count"], 6)
            self.assertTrue(out_pptx.is_file())
            self.assertEqual(bdata["sha256"], hashlib.sha256(out_pptx.read_bytes()).hexdigest())
            with zipfile.ZipFile(out_pptx, "r") as zf:
                self.assertIn("ppt/presentation.xml", zf.namelist())
                self.assertIn("ppt/slides/slide6.xml", zf.namelist())
                self.assertIn("ppt/media/image1.png", zf.namelist())

            # 2. Preflight PPTX + clean assets
            pproc = _run_cli(
                PREFLIGHT_SCRIPT,
                ["--pptx", str(out_pptx), "--assets", str(assets_dir), "--banned", "SecretCodename", "--json"],
            )
            self.assertEqual(pproc.returncode, 0, pproc.stdout + pproc.stderr)
            pdata = json.loads(pproc.stdout)
            self.assertTrue(pdata["ok"])
            self.assertEqual(pdata["slide_count"], 6)
            self.assertEqual(pdata["p0_count"], 0)
            self.assertEqual(pdata["p1_count"], 0)

            # 3. Audit PPTX + 6 HD screenshots + facts baseline + verify read-only invariant
            for i in range(1, 7):
                _make_png(shots_dir / f"slide_{i:02d}.png", 1280, 720, rgba=False, corner_rgba=(255, 255, 255, 255))
            facts_path = root / "facts.json"
            facts_path.write_text(
                json.dumps({"required_facts": ["99.98%", "42 ms"], "forbidden_claims": ["Unverified Claim"]}),
                encoding="utf-8",
            )

            before_sha = hashlib.sha256(out_pptx.read_bytes()).hexdigest()
            before_files = sorted(p.name for p in root.rglob("*"))

            aproc = _run_cli(
                AUDIT_SCRIPT,
                [
                    "--pptx",
                    str(out_pptx),
                    "--shots",
                    str(shots_dir),
                    "--assets",
                    str(assets_dir),
                    "--facts",
                    str(facts_path),
                    "--banned",
                    "SecretCodename",
                    "--json",
                ],
            )
            self.assertEqual(aproc.returncode, 0, aproc.stdout + aproc.stderr)
            adata = json.loads(aproc.stdout)
            self.assertTrue(adata["ok"])
            self.assertEqual(adata["verdict"], "PASS")
            self.assertTrue(adata["read_only"])
            self.assertEqual(adata["mutations"], 0)
            self.assertEqual(adata["counts"]["p0"], 0)
            self.assertEqual(adata["counts"]["p1"], 0)
            self.assertTrue(adata["gates"]["gate_a_coverage_structure"]["pass"])
            self.assertTrue(adata["gates"]["gate_b_redlines_typography"]["pass"])
            self.assertTrue(adata["gates"]["gate_c_visual_tokens_assets"]["pass"])

            # Verify zero filesystem mutation by slides_audit.py
            self.assertEqual(before_sha, hashlib.sha256(out_pptx.read_bytes()).hexdigest())
            self.assertEqual(before_files, sorted(p.name for p in root.rglob("*")))

    def test_preflight_detects_ooxml_pptx_redlines_and_secret_redaction(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_pptx = root / "bad.pptx"
            fake_secret = "sk-" + "live-" + "AlphaBeta99887766"
            # Construct a minimal OOXML .pptx with emoji, banned term, setting.svg, tiny font, TODO, orphan CJK, and secret
            cjk_line1 = "\u672c\u5b63\u5ea6\u5e73\u53f0\u6838\u5fc3\u6307\u6807\u6301\u7eed\u63d0\u5347"
            cjk_orphan = "\u660e\u663e"
            slide1 = (
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<p:sld xmlns:a="http://schemas.openxmlformats.org/drawingml/2006/main" '
                'xmlns:p="http://schemas.openxmlformats.org/presentationml/2006/main">'
                "<p:cSld><p:spTree><p:sp><p:txBody><a:bodyPr/>"
                f'<a:p><a:r><a:rPr sz="800"/><a:t>Launch \U0001F680 TODO ProjectOmega {fake_secret} setting.svg</a:t></a:r></a:p>'
                f'<a:p><a:r><a:rPr sz="1200"/><a:t>{cjk_line1}</a:t></a:r><a:br/><a:r><a:rPr sz="1200"/><a:t>{cjk_orphan}</a:t></a:r></a:p>'
                "</p:txBody></p:sp></p:spTree></p:cSld></p:sld>"
            )
            with zipfile.ZipFile(bad_pptx, "w") as zf:
                zf.writestr("ppt/slides/slide1.xml", slide1)

            proc = _run_cli(PREFLIGHT_SCRIPT, ["--pptx", str(bad_pptx), "--banned", "ProjectOmega", "--json"])
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ok"])
            rules = {f["rule"] for f in data["findings"]}
            self.assertIn("zero_emoji", rules)
            self.assertIn("banned_term", rules)
            self.assertIn("icon_fallback_setting_svg", rules)
            self.assertIn("placeholder_text", rules)
            self.assertIn("font_below_hard_floor", rules)
            self.assertIn("cjk_orphan_line", rules)
            # Ensure secret was redacted from JSON output
            self.assertNotIn(fake_secret, proc.stdout)
            self.assertIn("[REDACTED_SECRET]", proc.stdout)

    def test_preflight_feishu_xml_and_white_seam_png_assets(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xml_path = root / "feishu_deck.xml"
            xml_path.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<slides xmlns="https://www.larkoffice.com/sml/2.0">'
                '<slide pageNumber="1">'
                '<shape id="s1" type="round-rect" presetHandlers="12" fill="rgba(29, 78, 216, 1)"/>'
                '<icon name="ai-chip" src="setting.svg"/>'
                '<text fontSize="8.5">Summary TBD \U0001F525 ConfidentialAlpha</text>'
                "</slide>"
                '<slide pageNumber="3">'
                '<text fontSize="10.0">Subtle caption below body floor</text>'
                "</slide>"
                "</slides>",
                encoding="utf-8",
            )
            assets_dir = root / "assets"
            assets_dir.mkdir()
            # Opaque white RGBA PNG (white seam) + low-res RGB PNG + rounded HTML chart
            _make_png(assets_dir / "white_seam.png", 900, 500, rgba=True, corner_rgba=(255, 255, 255, 255))
            _make_png(assets_dir / "low_rgb.png", 400, 200, rgba=False, corner_rgba=(10, 20, 30, 255))
            (assets_dir / "chart.html").write_text("<div style='border-radius: 16px'>chart</div>", encoding="utf-8")

            proc = _run_cli(
                PREFLIGHT_SCRIPT,
                ["--xml", str(xml_path), "--assets", str(assets_dir), "--banned", "ConfidentialAlpha", "--json"],
            )
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            rules = {f["rule"] for f in data["findings"]}
            self.assertIn("zero_emoji", rules)
            self.assertIn("banned_term", rules)
            self.assertIn("icon_fallback_setting_svg", rules)
            self.assertIn("known_fallback_icon_name", rules)
            self.assertIn("placeholder_text", rules)
            self.assertIn("font_below_hard_floor", rules)
            self.assertIn("font_below_body_floor", rules)
            self.assertIn("excessive_corner_radius", rules)
            self.assertIn("page_number_gap", rules)
            self.assertIn("png_opaque_white_corners", rules)
            self.assertIn("png_no_alpha_channel", rules)
            self.assertIn("asset_low_resolution", rules)
            self.assertIn("chart_border_radius_exceeded", rules)

    def test_audit_gate_a_missing_screenshots_is_p0_and_gate_b_c_fail_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            xml_path = root / "clean_3slides.xml"
            xml_path.write_text(
                '<?xml version="1.0" encoding="UTF-8"?>'
                '<slides xmlns="https://www.larkoffice.com/sml/2.0">'
                '<slide pageNumber="1"><text fontSize="22" color="#111827">Slide One Conclusion</text></slide>'
                '<slide pageNumber="2"><text fontSize="14" color="#1D4ED8">Slide Two Evidence</text></slide>'
                '<slide pageNumber="3"><text fontSize="12" color="#525B6B">Slide Three Next Steps</text></slide>'
                "</slides>",
                encoding="utf-8",
            )
            shots_dir = root / "shots"
            shots_dir.mkdir()
            # Only 2 screenshots for a 3-slide deck -> Gate A P0!
            _make_png(shots_dir / "s1.png", 1280, 720, rgba=False)
            _make_png(shots_dir / "s2.png", 1280, 720, rgba=False)

            proc = _run_cli(AUDIT_SCRIPT, ["--xml", str(xml_path), "--shots", str(shots_dir), "--json"])
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertEqual(data["verdict"], "REVISE")
            self.assertTrue(data["read_only"])
            self.assertEqual(data["mutations"], 0)
            self.assertFalse(data["gates"]["gate_a_coverage_structure"]["pass"])
            self.assertEqual(data["missing_shots"], 1)
            self.assertGreaterEqual(data["counts"]["p0"], 1)
            self.assertIn("missing_slide_screenshots", {f["rule"] for f in data["findings"]})

            # Adding the 3rd HD screenshot flips verdict to PASS
            _make_png(shots_dir / "s3.png", 1280, 720, rgba=False)
            proc2 = _run_cli(AUDIT_SCRIPT, ["--xml", str(xml_path), "--shots", str(shots_dir), "--json"])
            self.assertEqual(proc2.returncode, 0, proc2.stdout)
            data2 = json.loads(proc2.stdout)
            self.assertEqual(data2["verdict"], "PASS")
            self.assertEqual(data2["counts"]["p0"], 0)
            self.assertEqual(data2["counts"]["p1"], 0)

    def test_builder_validation_and_missing_python_pptx_clean_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            bad_spec = root / "bad_spec.json"
            bad_spec.write_text(
                json.dumps(
                    {
                        "slides": [
                            {"layout": "cover", "title": "Bad \U0001F680 TODO", "font_size_pt": 8.0},
                        ]
                    }
                ),
                encoding="utf-8",
            )
            out_pptx = root / "out.pptx"
            proc = _run_cli(BUILD_SCRIPT, ["--spec", str(bad_spec), "--out", str(out_pptx), "--json"])
            self.assertEqual(proc.returncode, 1)
            data = json.loads(proc.stdout)
            self.assertFalse(data["ok"])
            self.assertEqual(data["error"], "spec_validation_failed")
            self.assertFalse(out_pptx.exists())

            # Test --engine python-pptx returns structured JSON (either success if installed or clean missing_dependency)
            good_spec = root / "good_spec.json"
            good_spec.write_text(json.dumps(_sample_clean_spec()), encoding="utf-8")
            proc2 = _run_cli(
                BUILD_SCRIPT,
                ["--spec", str(good_spec), "--out", str(out_pptx), "--engine", "python-pptx", "--json"],
            )
            data2 = json.loads(proc2.stdout)
            self.assertEqual(proc2.stderr.strip(), "", "no unhandled traceback permitted")
            if proc2.returncode == 0:
                self.assertTrue(data2["ok"])
                self.assertEqual(data2["engine"], "python-pptx")
            else:
                self.assertFalse(data2["ok"])
                self.assertEqual(data2["error"], "missing_dependency")
                self.assertIn("uv run --with python-pptx", data2["remediation"])

    def test_adversarial_symlink_and_zip_slip_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            real_xml = root / "real.xml"
            real_xml.write_text("<slides><slide><text fontSize='12'>Ok</text></slide></slides>", encoding="utf-8")
            link_xml = root / "link.xml"
            link_xml.symlink_to(real_xml)

            for script in (PREFLIGHT_SCRIPT, AUDIT_SCRIPT):
                proc = _run_cli(script, ["--xml", str(link_xml), "--json"])
                self.assertEqual(proc.returncode, 1)
                data = json.loads(proc.stdout)
                self.assertFalse(data["ok"])

            # Zip-Slip .pptx archive must be rejected fail-closed
            slip_pptx = root / "slip.pptx"
            with zipfile.ZipFile(slip_pptx, "w") as zf:
                zf.writestr("../escape.txt", "bad")
                zf.writestr("ppt/slides/slide1.xml", "<p:sld/>")
            pproc = _run_cli(PREFLIGHT_SCRIPT, ["--pptx", str(slip_pptx), "--json"])
            self.assertEqual(pproc.returncode, 1)
            self.assertIn("Zip-Slip", pproc.stdout)

            aproc = _run_cli(AUDIT_SCRIPT, ["--pptx", str(slip_pptx), "--json"])
            self.assertEqual(aproc.returncode, 1)
            self.assertIn("Zip-Slip", aproc.stdout)

    def test_zip_bomb_and_png_zlib_bomb_rejected_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)

            # 1. Oversized compressed .pptx member (> 16 MiB of zeros compressed tiny)
            bomb_pptx = root / "bomb.pptx"
            oversized_payload = b"\x00" * (17 * 1024 * 1024)
            with zipfile.ZipFile(bomb_pptx, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr("ppt/slides/slide1.xml", oversized_payload)

            for script in (PREFLIGHT_SCRIPT, AUDIT_SCRIPT):
                proc = _run_cli(script, ["--pptx", str(bomb_pptx), "--json"])
                self.assertEqual(proc.returncode, 1, proc.stdout + proc.stderr)
                self.assertEqual(proc.stderr.strip(), "")
                data = json.loads(proc.stdout)
                self.assertFalse(data["ok"])
                self.assertEqual(data["error"], "zip_bomb_cap_exceeded")
                self.assertTrue(
                    any(f.get("rule") == "zip_bomb_cap_exceeded" and f.get("severity") == "P0" for f in data["findings"])
                )

            # 2. PNG with tiny IHDR (10x10) whose IDAT zlib stream expands past 64 MiB cap
            assets_dir = root / "bomb_assets"
            assets_dir.mkdir()
            png_bomb = assets_dir / "zlib_bomb.png"

            def _chunk(ctype: bytes, cdata: bytes) -> bytes:
                crc = zlib.crc32(ctype + cdata) & 0xFFFFFFFF
                return struct.pack(">I", len(cdata)) + ctype + cdata + struct.pack(">I", crc)

            ihdr = struct.pack(">IIBBBBB", 10, 10, 8, 6, 0, 0, 0)
            comp = zlib.compressobj(level=1)
            one_mb = b"\x00" * (1024 * 1024)
            idat_parts = [comp.compress(one_mb) for _ in range(65)]
            idat_parts.append(comp.flush())
            idat_blob = b"".join(idat_parts)
            png_bomb.write_bytes(
                b"\x89PNG\r\n\x1a\n"
                + _chunk(b"IHDR", ihdr)
                + _chunk(b"IDAT", idat_blob)
                + _chunk(b"IEND", b"")
            )

            pproc = _run_cli(PREFLIGHT_SCRIPT, ["--assets", str(assets_dir), "--json"])
            self.assertEqual(pproc.returncode, 1, pproc.stdout + pproc.stderr)
            pdata = json.loads(pproc.stdout)
            self.assertFalse(pdata["ok"])
            self.assertTrue(
                any(
                    f.get("rule") == "invalid_png" and "png_zlib_bomb_cap_exceeded" in f.get("message", "")
                    for f in pdata["findings"]
                )
            )

            # Also verify slides_audit.py rejects the PNG zlib bomb cleanly
            clean_xml = root / "ok.xml"
            clean_xml.write_text(
                '<slides xmlns="https://www.larkoffice.com/sml/2.0"><slide><text fontSize="14">Clean Slide</text></slide></slides>',
                encoding="utf-8",
            )
            aproc = _run_cli(AUDIT_SCRIPT, ["--xml", str(clean_xml), "--assets", str(assets_dir), "--json"])
            self.assertEqual(aproc.returncode, 1, aproc.stdout + aproc.stderr)
            adata = json.loads(aproc.stdout)
            self.assertEqual(adata["verdict"], "REVISE")
            self.assertTrue(
                any(
                    f.get("rule") == "invalid_png" and "png_zlib_bomb_cap_exceeded" in f.get("message", "")
                    for f in adata["findings"]
                )
            )

    def test_public_core_zero_vendor_company_or_personal_leaks(self) -> None:
        # Construct forbidden vendor/personal strings dynamically to keep test file OSS-clean
        forbidden = [
            "cda" + "2026",
            "china " + "electronics",
            "/" + "Users/",
            "/" + "home/",
            "pobbot" + "vault",
        ]
        # Exact uppercase acronym check with word boundary
        acronym = ("C" + "E" + "C").lower()
        for path in sorted(SKILL_DIR.rglob("*")):
            if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
                continue
            txt = path.read_text(encoding="utf-8")
            low = txt.lower()
            for term in forbidden:
                self.assertNotIn(term.lower(), low, f"Leak term found in {path.name}")
            if path.name != Path(__file__).name:
                # Word-boundary check for company acronym
                import re as _re

                self.assertIsNone(
                    _re.search(rf"\b{_re.escape(acronym)}\b", low),
                    f"Company acronym found in {path.name}",
                )
                # Ensure zero CJK characters in SKILL.md and scripts/
                self.assertIsNone(
                    _re.search(r"[\u3400-\u4dbf\u4e00-\u9fff\uf900-\ufaff]", txt),
                    f"CJK character found in Public Core file {path.name}",
                )


if __name__ == "__main__":
    unittest.main()
