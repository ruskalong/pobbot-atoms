"""Unit tests for Wave 1 zero-PII pobbot-atoms skill scripts (temp dirs + dry-run only)."""

from __future__ import annotations

import importlib.util
import json
import os
import stat
import struct
import subprocess
import sys
import tempfile
import unittest
import zlib
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILLS_DIR = REPO_ROOT / "core" / "skills"

IOS_MATRIX = SKILLS_DIR / "ios-visual-matrix" / "scripts" / "ios_sim_matrix.py"
BLOAT_SCAN = SKILLS_DIR / "code-bloat-scan" / "scripts" / "scan_code_bloat.py"
DEVICE_SHIP = SKILLS_DIR / "ios-device-ship" / "scripts" / "ios_devicectl_ship.sh"
CLEANROOM = SKILLS_DIR / "cleanroom-security" / "scripts" / "cleanroom_audit.py"
CLAIMS_CHECK = SKILLS_DIR / "claims-vs-code" / "scripts" / "check_claims_vs_code.py"

ALL_SCRIPTS = [IOS_MATRIX, BLOAT_SCAN, DEVICE_SHIP, CLEANROOM, CLAIMS_CHECK]
ALL_SKILL_MDS = [
    SKILLS_DIR / "ios-visual-matrix" / "SKILL.md",
    SKILLS_DIR / "code-bloat-scan" / "SKILL.md",
    SKILLS_DIR / "ios-device-ship" / "SKILL.md",
    SKILLS_DIR / "cleanroom-security" / "SKILL.md",
    SKILLS_DIR / "claims-vs-code" / "SKILL.md",
]


def _make_png(width: int, height: int, pixels_rgb: list[tuple[int, int, int]], alpha: bool = False) -> bytes:
    """Build a valid non-interlaced 8-bit PNG using stdlib only."""
    color_type = 6 if alpha else 2

    def chunk(tag: bytes, payload: bytes) -> bytes:
        crc = zlib.crc32(tag + payload) & 0xFFFFFFFF
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", crc)

    raw = bytearray()
    for y in range(height):
        raw.append(0)  # Filter type 0 (None)
        for x in range(width):
            r, g, b = pixels_rgb[y * width + x]
            raw.extend((r, g, b))
            if alpha:
                raw.append(255)
    ihdr = struct.pack(">IIBBBBB", width, height, 8, color_type, 0, 0, 0)
    idat = zlib.compress(bytes(raw))
    return b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", ihdr) + chunk(b"IDAT", idat) + chunk(b"IEND", b"")


def _load_module(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class TestWave1CommonContracts(unittest.TestCase):
    def test_scripts_executable_and_help(self) -> None:
        for script in ALL_SCRIPTS:
            self.assertTrue(script.is_file(), f"missing script: {script}")
            mode = script.stat().st_mode
            self.assertTrue(mode & stat.S_IXUSR, f"script not executable: {script}")
            cmd = ["sh", str(script), "--help"] if script.suffix == ".sh" else [sys.executable, str(script), "--help"]
            proc = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=15)
            self.assertEqual(proc.returncode, 0, f"--help failed for {script}: {proc.stderr}")
            self.assertIn("--json", proc.stdout, f"--json missing from help for {script}")

    def test_skill_docs_concise(self) -> None:
        for doc in ALL_SKILL_MDS:
            self.assertTrue(doc.is_file(), f"missing SKILL.md: {doc}")
            lines = doc.read_text(encoding="utf-8").splitlines()
            self.assertLessEqual(len(lines), 40, f"{doc} exceeds 40 lines ({len(lines)})")
            self.assertTrue(lines[0].strip() == "---", f"{doc} missing YAML frontmatter")


class TestIosVisualMatrix(unittest.TestCase):
    def test_dry_run_with_mock_simctl_json(self) -> None:
        mock_payload = {
            "devices": {
                "com.apple.CoreSimulator.SimRuntime.iOS-18-0": [
                    {"name": "iPhone 16", "udid": "SIM-UUID-0001", "isAvailable": True, "state": "Shutdown"},
                    {"name": "iPhone SE", "udid": "SIM-UUID-0002", "isAvailable": True, "state": "Shutdown"},
                    {"name": "Old iPhone", "udid": "SIM-UUID-0003", "isAvailable": False, "state": "Shutdown"},
                ],
                "com.apple.CoreSimulator.SimRuntime.watchOS-11-0": [
                    {"name": "Apple Watch", "udid": "SIM-UUID-0004", "isAvailable": True, "state": "Shutdown"},
                ],
            }
        }
        with tempfile.TemporaryDirectory() as tmp:
            snap = Path(tmp) / "simctl.json"
            snap.write_text(json.dumps(mock_payload), encoding="utf-8")
            proc = subprocess.run(
                [
                    sys.executable,
                    str(IOS_MATRIX),
                    "--simctl-json",
                    str(snap),
                    "--devices",
                    "iPhone 16",
                    "--appearances",
                    "light,dark",
                    "--locales",
                    "en_US,zh_Hans",
                    "--out-dir",
                    str(Path(tmp) / "out"),
                    "--dry-run",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual(report["devices_discovered"], 2)
            self.assertEqual(report["devices_selected"], 1)
            self.assertEqual(report["matrix_count"], 4)
            self.assertEqual(report["summary"]["planned"], 4)

    def test_png_blank_and_varied_detection_stdlib(self) -> None:
        mod = _load_module("ios_sim_matrix_mod", IOS_MATRIX)
        with tempfile.TemporaryDirectory() as tmp:
            blank_png = Path(tmp) / "blank.png"
            blank_png.write_bytes(_make_png(16, 16, [(240, 240, 240)] * 256, alpha=True))
            varied_pixels = [((x * 15) % 256, (y * 15) % 256, ((x + y) * 8) % 256) for y in range(16) for x in range(16)]
            ok_png = Path(tmp) / "varied.png"
            ok_png.write_bytes(_make_png(16, 16, varied_pixels, alpha=False))
            bad_png = Path(tmp) / "bad.png"
            bad_png.write_bytes(b"not a png")

            # Force stdlib path regardless of whether Pillow is installed.
            orig = mod._analyze_pixels_pil
            mod._analyze_pixels_pil = lambda _p: None
            try:
                res_blank = mod.analyze_png(blank_png)
                res_ok = mod.analyze_png(ok_png)
                res_bad = mod.analyze_png(bad_png)
            finally:
                mod._analyze_pixels_pil = orig

            self.assertEqual(res_blank["status"], "blank")
            self.assertEqual(res_blank["decoder"], "stdlib")
            self.assertEqual(res_ok["status"], "ok")
            self.assertEqual(res_ok["decoder"], "stdlib")
            self.assertEqual(res_bad["status"], "error")


class TestCodeBloatScan(unittest.TestCase):
    def test_detects_oversized_mixed_and_hard_fail(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            # Soft oversized Swift file mixing UI + network + db
            swift_lines = [
                "import SwiftUI",
                "import Foundation",
                "import CoreData",
                "import URLSession",
                "func bigHelper() {",
            ] + ["    let value = 1"] * 90 + ["}"] + ["// pad"] * 320
            (root / "MassiveView.swift").write_text("\n".join(swift_lines), encoding="utf-8")

            # Hard oversized Python file with oversized function
            py_lines = ["def giant():"] + ["    x = 1"] * 95 + ["x = 0"] * 1450
            (root / "huge.py").write_text("\n".join(py_lines), encoding="utf-8")

            # Clean file
            (root / "clean.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")

            proc1 = subprocess.run(
                [
                    sys.executable,
                    str(BLOAT_SCAN),
                    "--root",
                    str(root),
                    "--max-file-lines",
                    "400",
                    "--hard-file-lines",
                    "1500",
                    "--max-fn-lines",
                    "80",
                    "--fail-on-hard",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc1.returncode, 2, proc1.stdout + proc1.stderr)
            report1 = json.loads(proc1.stdout)
            self.assertEqual(report1["summary"]["hard_files"], 1)
            self.assertEqual(report1["summary"]["soft_files"], 1)
            self.assertGreaterEqual(report1["summary"]["oversized_functions"], 2)
            self.assertEqual(report1["summary"]["mixed_concern_files"], 1)
            self.assertFalse(report1["ok"])

            # Determinism check
            proc2 = subprocess.run(
                [
                    sys.executable,
                    str(BLOAT_SCAN),
                    "--root",
                    str(root),
                    "--fail-on-hard",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc1.stdout, proc2.stdout)


class TestIosDeviceShip(unittest.TestCase):
    def test_dry_run_and_temp_cleanup(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_proj = Path(tmp) / "Demo.xcodeproj"
            fake_proj.mkdir()
            env = dict(os.environ)
            env["TMPDIR"] = tmp
            proc = subprocess.run(
                [
                    "sh",
                    str(DEVICE_SHIP),
                    "--project",
                    str(fake_proj),
                    "--scheme",
                    "Demo",
                    "--bundle-id",
                    "com.example.demo",
                    "--udid",
                    "TEST-UDID-0001",
                    "--skip-hotspot-check",
                    "--dry-run",
                    "--json",
                ],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertTrue(report["dry_run"])
            self.assertTrue(report["derived_data_cleaned"])
            self.assertEqual(report["steps"]["build"], "planned")
            self.assertEqual(report["device"]["udid"], "TEST-UDID-0001")
            leftovers = [p for p in Path(tmp).iterdir() if p.name.startswith("ios-ship-")]
            self.assertEqual(leftovers, [], f"temp files leaked: {leftovers}")

    def test_invalid_project_extension_returns_json_error(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            bad = Path(tmp) / "Demo.txt"
            bad.write_text("x", encoding="utf-8")
            proc = subprocess.run(
                ["sh", str(DEVICE_SHIP), "--project", str(bad), "--scheme", "Demo", "--json"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2)
            report = json.loads(proc.stdout)
            self.assertFalse(report["ok"])


class TestCleanroomSecurity(unittest.TestCase):
    def test_clean_target_and_env_i_smoke(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "clean_pkg"
            target.mkdir()
            (target / "app.py").write_text("print('ok')\n", encoding="utf-8")
            (target / ".env.example").write_text("TOKEN=\n", encoding="utf-8")

            env = dict(os.environ)
            env["AMBIENT_SECRET_SHOULD_NOT_LEAK"] = "dummy-value"
            smoke = f"{sys.executable} -c 'import json, os; print(json.dumps(sorted(os.environ.keys())))'"
            proc = subprocess.run(
                [sys.executable, str(CLEANROOM), "--target", str(target), "--cmd", smoke, "--json"],
                capture_output=True,
                text=True,
                env=env,
                check=False,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertTrue(report["summary"]["probes_ok"])
            self.assertTrue(report["cleanup"]["all_removed"])
            self.assertEqual(report["summary"]["total_findings"], 0)
            self.assertEqual(len(report["symlink_probes"]), 2)
            if Path("/private/tmp").is_dir():
                self.assertTrue(report["symlink_pair_differs"])
            stdout_env = json.loads(report["smoke_command"]["stdout_tail"])
            self.assertNotIn("AMBIENT_SECRET_SHOULD_NOT_LEAK", stdout_env)

    def test_dirty_target_findings(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            target = Path(tmp) / "dirty_pkg"
            target.mkdir()
            outside = Path(tmp) / "outside.txt"
            outside.write_text("outside", encoding="utf-8")

            # Construct sensitive test fixtures dynamically to keep this test file leak-free.
            fake_home = "/" + "Users" + "/" + "sampleperson" + "/code"
            fake_key_hdr = "-----" + "BEGIN " + "RSA PRIVATE KEY" + "-----"
            (target / "config.py").write_text(f"DIR = '{fake_home}'\n", encoding="utf-8")
            (target / "secret.pem").write_text(fake_key_hdr + "\nbody\n", encoding="utf-8")
            (target / ".env").write_text("A=1\n", encoding="utf-8")
            os.symlink(str(outside), str(target / "escape_sym"))

            proc = subprocess.run(
                [
                    sys.executable,
                    str(CLEANROOM),
                    "--target",
                    str(target),
                    "--fail-on-findings",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=20,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            rules = {f["rule"] for f in report["findings"]}
            self.assertIn("hardcoded_personal_path", rules)
            self.assertIn("private_key_header", rules)
            self.assertIn("sensitive_file", rules)
            self.assertIn("symlink_escape", rules)
            self.assertTrue(report["cleanup"]["all_removed"])


class TestClaimsVsCode(unittest.TestCase):
    def test_flags_discrepancies_with_file_line(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            docs = Path(tmp) / "docs"
            src = Path(tmp) / "src"
            docs.mkdir()
            src.mkdir()
            (docs / "README.md").write_text(
                "\n".join(
                    [
                        "Runs 100% offline with zero network calls.",
                        "No telemetry ever.",
                        "Free forever with no subscription.",
                        "Upgrade to Pro tier for extras.",
                        "Open source under MIT license.",
                        "Under 10 MB and starts in 50 ms.",
                    ]
                ),
                encoding="utf-8",
            )
            (src / "Client.swift").write_text(
                "\n".join(
                    [
                        "import Foundation",
                        "let u = URLSession.shared",
                        'let endpoint = "https://api.service.invalid/v1"',
                        "import Mixpanel",
                    ]
                ),
                encoding="utf-8",
            )
            (src / "Info.plist").write_text(
                "<plist><key>NSUserTrackingUsageDescription</key><string>x</string></plist>\n",
                encoding="utf-8",
            )
            (src / "Billing.swift").write_text("import StoreKit\n", encoding="utf-8")

            proc = subprocess.run(
                [
                    sys.executable,
                    str(CLAIMS_CHECK),
                    "--docs",
                    str(docs),
                    "--src",
                    str(src),
                    "--fail-on-discrepancy",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 2, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            rule_ids = {d["rule_id"] for d in report["discrepancies"]}
            self.assertIn("offline_vs_network", rule_ids)
            self.assertIn("zero_network_vs_network", rule_ids)
            self.assertIn("no_telemetry_vs_analytics", rule_ids)
            self.assertIn("free_forever_vs_billing", rule_ids)
            self.assertIn("open_source_missing_license", rule_ids)
            self.assertIn("verify_numeric_size_mb", rule_ids)
            self.assertIn("verify_numeric_latency_ms", rule_ids)
            for item in report["discrepancies"]:
                self.assertIn(":", item["claim_location"])

    def test_clean_repo_passes(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            docs = root / "docs"
            src = root / "src"
            docs.mkdir()
            src.mkdir()
            (root / "LICENSE").write_text("MIT\n", encoding="utf-8")
            (docs / "README.md").write_text(
                "Open source offline tool with no telemetry.\n", encoding="utf-8"
            )
            (src / "app.py").write_text(
                'SCHEMA = "https://json-schema.org/draft/2020-12/schema"\n',
                encoding="utf-8",
            )
            proc = subprocess.run(
                [
                    sys.executable,
                    str(CLAIMS_CHECK),
                    "--docs",
                    str(docs),
                    "--src",
                    str(src),
                    "--fail-on-discrepancy",
                    "--json",
                ],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
            report = json.loads(proc.stdout)
            self.assertTrue(report["ok"])
            self.assertEqual(report["summary"]["high_discrepancies"], 0)
            self.assertEqual(report["summary"]["medium_discrepancies"], 0)


if __name__ == "__main__":
    unittest.main()
