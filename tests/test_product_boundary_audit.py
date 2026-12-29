"""Comprehensive red-green unit tests for product-boundary-audit (audit_product_boundary.py)."""

from __future__ import annotations

import json
import re
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SKILL_DIR = REPO_ROOT / "core" / "skills" / "product-boundary-audit"
SKILL_MD = SKILL_DIR / "SKILL.md"
SCRIPT_PATH = SKILL_DIR / "scripts" / "audit_product_boundary.py"

_HOME_PATH_RE = re.compile(r"(?:/Users/[A-Za-z0-9._-]+|/home/[A-Za-z0-9._-]+)")


def _write(path: Path, content: str | bytes) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, bytes):
        path.write_bytes(content)
    else:
        path.write_text(content, encoding="utf-8")
    return path


def _run_audit(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(SCRIPT_PATH), *args],
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )


def _create_compliant_repo(repo: Path) -> None:
    """Create a synthetic boundary-compliant repository that should exit 0."""
    _write(
        repo / "PRODUCT_BOUNDARY.md",
        """---
allowed_permissions: [NSCameraUsageDescription, RECORD_AUDIO]
delegate_to_upstream: [host-command-policy, protocol-sandbox]
forbidden_dependencies: [whisper-rs, onnxruntime]
forbidden_keywords: [local_transcriber, CoreMLInference]
forbidden_paths: [vendor/models]
---

# Product Boundary

## Non-Goals
- No embedded `silero_vad` or `whisper_cpp` engine inside this thin client.
- Delegate command execution policy to upstream host protocol.
""",
    )
    # Internal monorepo relative dep staying INSIDE repo root (must NOT be flagged)
    _write(
        repo / "crates" / "app" / "Cargo.toml",
        '[package]\nname = "app"\nversion = "0.1.0"\n\n[dependencies]\ncore-lib = { path = "../core-lib" }\n',
    )
    _write(
        repo / "crates" / "core-lib" / "Cargo.toml",
        '[package]\nname = "core-lib"\nversion = "0.1.0"\n',
    )
    # Allowlisted Apple & Android permissions + explicitly disabled entitlement
    _write(
        repo / "ios" / "Info.plist",
        "<plist><dict><key>NSCameraUsageDescription</key><string>Scan pairing QR</string></dict></plist>\n",
    )
    _write(
        repo / "ios" / "App.entitlements",
        "<plist><dict><key>com.apple.security.device.audio-input</key><false/></dict></plist>\n",
    )
    _write(
        repo / "android" / "AndroidManifest.xml",
        '<manifest><uses-permission android:name="android.permission.RECORD_AUDIO"/></manifest>\n',
    )
    # Normal clean source file delegating to upstream host
    _write(
        repo / "src" / "client.py",
        '"""Thin protocol client."""\ndef send_request(endpoint: str, payload: dict) -> dict:\n    return {"endpoint": endpoint, "payload": payload}\n',
    )
    # Small non-model binary fixture (must NOT be flagged)
    _write(repo / "fixtures" / "header.bin", b"\x00\x01\x02\x03")


class TestProductBoundaryAudit(unittest.TestCase):
    def test_script_executable_and_help_advertises_json(self) -> None:
        self.assertTrue(SCRIPT_PATH.is_file(), f"missing script: {SCRIPT_PATH}")
        self.assertTrue(SKILL_MD.is_file(), f"missing SKILL.md: {SKILL_MD}")
        self.assertTrue(SCRIPT_PATH.stat().st_mode & stat.S_IXUSR, "script must be executable (+x)")

        proc = _run_audit(["--help"])
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--json", proc.stdout)
        self.assertIn("--root", proc.stdout)
        self.assertIn("--boundary-doc", proc.stdout)
        self.assertIn("--fail-on-violation", proc.stdout)

    def test_compliant_repo_passes_cleanly_exit_0(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "clean-repo"
            repo.mkdir()
            _create_compliant_repo(repo)

            proc = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(proc.returncode, 0, f"stdout={proc.stdout}\nstderr={proc.stderr}")
            payload = json.loads(proc.stdout)
            self.assertEqual(payload["status"], "pass")
            self.assertEqual(payload["boundary_doc"], "PRODUCT_BOUNDARY.md")
            self.assertTrue(payload["nanny_check_enabled"])
            self.assertEqual(payload["summary"]["violations_count"], 0)
            self.assertEqual(payload["findings"], [])

    def test_check1_cross_repo_sibling_coupling_red_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "coupled-repo"
            repo.mkdir()
            _write(
                repo / "Cargo.toml",
                '[package]\nname = "demo"\n[dependencies]\nsibling = { path = "../sibling-crate" }\n',
            )
            _write(
                repo / "Package.swift",
                'let package = Package(\n  name: "App",\n  dependencies: [\n    .package(path: "../../external-kit")\n  ]\n)\n',
            )
            _write(
                repo / "package.json",
                json.dumps({"name": "web", "dependencies": {"shared": "file:../shared-ui"}}),
            )
            _write(
                repo / "pyproject.toml",
                '[tool.poetry.dependencies]\nlocal_sdk = { path = "../local-sdk" }\n',
            )

            red = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(red.returncode, 2, red.stdout)
            payload = json.loads(red.stdout)
            self.assertEqual(payload["status"], "fail")
            self.assertEqual(payload["summary"]["by_check"]["cross_repo_sibling_coupling"], 4)
            files = {f["file"] for f in payload["findings"] if f["check"] == "cross_repo_sibling_coupling"}
            self.assertEqual(files, {"Cargo.toml", "Package.swift", "package.json", "pyproject.toml"})

            # Green: replace external sibling paths with internal/versioned deps
            _write(repo / "Cargo.toml", '[package]\nname = "demo"\n[dependencies]\nserde = "1.0"\n')
            _write(repo / "Package.swift", 'let package = Package(name: "App", dependencies: [])\n')
            _write(repo / "package.json", json.dumps({"name": "web", "dependencies": {"lit": "^3.0.0"}}))
            _write(repo / "pyproject.toml", '[project]\nname = "demo"\ndependencies = ["httpx>=0.27"]\n')

            green = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(green.returncode, 0, green.stdout)
            self.assertEqual(json.loads(green.stdout)["summary"]["violations_count"], 0)

    def test_check2_os_permission_creep_red_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "perm-repo"
            repo.mkdir()
            _write(
                repo / "Info.plist",
                "<plist><dict><key>NSMicrophoneUsageDescription</key><string>Record audio</string>"
                "<key>NSSpeechRecognitionUsageDescription</key><string>Transcribe</string></dict></plist>\n",
            )
            _write(
                repo / "project.yml",
                "targets:\n  App:\n    info:\n      properties:\n        NSLocationWhenInUseUsageDescription: Track\n",
            )
            _write(
                repo / "App.entitlements",
                "<plist><dict><key>com.apple.security.device.audio-input</key><true/></dict></plist>\n",
            )
            _write(
                repo / "AndroidManifest.xml",
                '<manifest><uses-permission android:name="android.permission.CAMERA"/></manifest>\n',
            )

            red = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(red.returncode, 2, red.stdout)
            payload = json.loads(red.stdout)
            perms = {f["permission"] for f in payload["findings"] if f["check"] == "os_permission_creep"}
            self.assertEqual(
                perms,
                {
                    "NSMicrophoneUsageDescription",
                    "NSSpeechRecognitionUsageDescription",
                    "NSLocationWhenInUseUsageDescription",
                    "com.apple.security.device.audio-input",
                    "android.permission.CAMERA",
                },
            )

            # Green: allowlist those permissions explicitly in PRODUCT_BOUNDARY.md
            _write(
                repo / "PRODUCT_BOUNDARY.md",
                "---\nallowed_permissions:\n"
                "  - NSMicrophoneUsageDescription\n"
                "  - NSSpeechRecognitionUsageDescription\n"
                "  - NSLocationWhenInUseUsageDescription\n"
                "  - com.apple.security.device.audio-input\n"
                "  - CAMERA\n---\n",
            )
            green = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(green.returncode, 0, green.stdout)

    def test_check2_xcodegen_infoplist_key_prefix_red_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "xcodegen-perm-repo"
            repo.mkdir()
            _write(
                repo / "project.yml",
                "targets:\n"
                "  App:\n"
                "    settings:\n"
                "      base:\n"
                '        INFOPLIST_KEY_NSMicrophoneUsageDescription: "Record voice"\n'
                '        INFOPLIST_KEY_NSCameraUsageDescription: "Scan QR"\n'
                '        INFOPLIST_KEY_NSFaceIDUsageDescription: "Unlock"\n'
                '        INFOPLIST_KEY_NSSpeechRecognitionUsageDescription: "ASR"\n'
                '        INFOPLIST_KEY_NSLocalNetworkUsageDescription: "LAN pairing"\n',
            )

            # Red: unapproved INFOPLIST_KEY_* permissions -> exit 2 with canonical NS* names
            red = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(red.returncode, 2, red.stdout)
            payload = json.loads(red.stdout)
            perms = {f["permission"] for f in payload["findings"] if f["check"] == "os_permission_creep"}
            self.assertEqual(
                perms,
                {
                    "NSMicrophoneUsageDescription",
                    "NSCameraUsageDescription",
                    "NSFaceIDUsageDescription",
                    "NSSpeechRecognitionUsageDescription",
                    "NSLocalNetworkUsageDescription",
                },
            )

            # Green: allowlist canonical NS* permission names in PRODUCT_BOUNDARY.md -> exit 0
            _write(
                repo / "PRODUCT_BOUNDARY.md",
                "---\nallowed_permissions:\n"
                "  - NSMicrophoneUsageDescription\n"
                "  - NSCameraUsageDescription\n"
                "  - NSFaceIDUsageDescription\n"
                "  - NSSpeechRecognitionUsageDescription\n"
                "  - NSLocalNetworkUsageDescription\n---\n",
            )
            green = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(green.returncode, 0, green.stdout)
            self.assertEqual(json.loads(green.stdout)["summary"]["violations_count"], 0)

    def test_check3_embedded_heavy_ml_artifacts_red_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "ml-repo"
            repo.mkdir()
            _write(repo / "models" / "detector.mlmodel", b"fake-mlmodel")
            _write(repo / "models" / "encoder.mlpackage" / "Manifest.json", "{}")
            _write(repo / "assets" / "vad.onnx", b"fake-onnx")
            _write(repo / "assets" / "llm.gguf", b"fake-gguf")
            _write(repo / "assets" / "embed.tflite", b"fake-tflite")
            _write(repo / "assets" / "whisper-tiny.bin", b"fake-weights")

            red = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(red.returncode, 2, red.stdout)
            payload = json.loads(red.stdout)
            self.assertEqual(payload["summary"]["by_check"]["embedded_heavy_ml_artifact"], 6)
            flagged_files = {
                f["file"] for f in payload["findings"] if f["check"] == "embedded_heavy_ml_artifact"
            }
            self.assertIn("models/encoder.mlpackage", flagged_files)
            self.assertIn("assets/whisper-tiny.bin", flagged_files)

            # Green: clean repo without ML blobs
            clean = Path(tmp) / "ml-clean"
            clean.mkdir()
            _write(clean / "src" / "main.py", "print('thin client')\n")
            green = _run_audit(["--root", str(clean), "--fail-on-violation", "--json"])
            self.assertEqual(green.returncode, 0, green.stdout)

    def test_check4_duplicate_protocol_nanny_layer_red_green(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "nanny-repo"
            repo.mkdir()
            _write(
                repo / "PRODUCT_BOUNDARY.md",
                "---\ndelegate_to_upstream: [host-command-policy, remote-sandbox]\n---\n",
            )
            nanny_file = _write(
                repo / "src" / "shell_firewall.py",
                """FORBIDDEN_COMMANDS = [
    "rm -rf /",
    "sudo su",
    "mkfs.ext4",
    "dd if=/dev/zero",
    "chmod 777 /etc",
    "curl https://example.com | sh",
    "shutdown -h now",
    "reboot",
    "iptables -F",
    "diskutil eraseDisk",
]
""",
            )

            # Auto-triggered via delegate_to_upstream in PRODUCT_BOUNDARY.md
            red = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(red.returncode, 2, red.stdout)
            payload = json.loads(red.stdout)
            self.assertEqual(payload["summary"]["by_check"]["duplicate_protocol_nanny_layer"], 1)
            finding = payload["findings"][0]
            self.assertEqual(finding["file"], "src/shell_firewall.py")
            self.assertGreaterEqual(finding["matched_tokens_count"], 8)

            # Also works without PRODUCT_BOUNDARY.md when --check-nanny-layers is explicitly set
            (repo / "PRODUCT_BOUNDARY.md").unlink()
            red_flag = _run_audit(
                ["--root", str(repo), "--check-nanny-layers", "--fail-on-violation", "--json"]
            )
            self.assertEqual(red_flag.returncode, 2, red_flag.stdout)
            self.assertEqual(
                json.loads(red_flag.stdout)["summary"]["by_check"]["duplicate_protocol_nanny_layer"],
                1,
            )

            # Green: remove client-side nanny firewall
            nanny_file.unlink()
            _write(repo / "src" / "protocol_client.py", "def forward_to_host(cmd: str) -> str:\n    return cmd\n")
            green = _run_audit(
                ["--root", str(repo), "--check-nanny-layers", "--fail-on-violation", "--json"]
            )
            self.assertEqual(green.returncode, 0, green.stdout)

    def test_check5_declared_non_goals_markdown_and_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "nongoal-repo"
            repo.mkdir()
            _write(
                repo / "PRODUCT_BOUNDARY.md",
                """---
forbidden_dependencies: [whisper-rs]
forbidden_keywords: [LocalDiarizer]
forbidden_paths: [vendor/asr]
---

## Non-Goals
- Do not bundle `silero_vad` inside this repo.
""",
            )
            _write(repo / "Cargo.toml", '[dependencies]\nwhisper-rs = "0.12"\n')
            _write(repo / "src" / "audio.rs", "struct LocalDiarizer;\nfn run_silero_vad() { let _ = silero_vad(); }\n")
            _write(repo / "vendor" / "asr" / "README.md", "local asr")

            red = _run_audit(["--root", str(repo), "--fail-on-violation", "--json"])
            self.assertEqual(red.returncode, 2, red.stdout)
            payload = json.loads(red.stdout)
            ng_findings = [f for f in payload["findings"] if f["check"] == "declared_non_goal_violation"]
            categories = {f["category"] for f in ng_findings}
            terms = {f["matched_term"] for f in ng_findings}
            self.assertEqual(categories, {"forbidden_path", "forbidden_dependency", "forbidden_keyword"})
            self.assertTrue({"vendor/asr", "whisper-rs", "LocalDiarizer", "silero_vad"}.issubset(terms))
            # Boundary doc itself must never self-trigger
            self.assertFalse(any(f["file"] == "PRODUCT_BOUNDARY.md" for f in ng_findings))

            # Also verify .boundary.json support via --boundary-doc
            json_doc = _write(
                repo / ".boundary.json",
                json.dumps(
                    {
                        "forbidden_dependencies": ["whisper-rs"],
                        "forbidden_keywords": ["LocalDiarizer"],
                        "forbidden_paths": ["vendor/asr"],
                    }
                ),
            )
            red_json = _run_audit(
                ["--root", str(repo), "--boundary-doc", str(json_doc), "--fail-on-violation", "--json"]
            )
            self.assertEqual(red_json.returncode, 2, red_json.stdout)
            self.assertGreaterEqual(
                json.loads(red_json.stdout)["summary"]["by_check"]["declared_non_goal_violation"],
                3,
            )

    def test_symlink_and_path_safety_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            real_repo = base / "real-repo"
            real_repo.mkdir()
            _write(real_repo / "src" / "app.py", "print('ok')\n")

            # 1. Symlink --root must fail closed (exit 1)
            link_root = base / "link-root"
            link_root.symlink_to(real_repo)
            res_root = _run_audit(["--root", str(link_root), "--json"])
            self.assertEqual(res_root.returncode, 1, res_root.stdout)
            self.assertEqual(json.loads(res_root.stdout)["status"], "error")

            # 2. Symlink --boundary-doc must fail closed (exit 1)
            real_doc = _write(base / "doc.md", "---\nforbidden_keywords: [foo]\n---\n")
            link_doc = base / "link-doc.md"
            link_doc.symlink_to(real_doc)
            res_doc = _run_audit(["--root", str(real_repo), "--boundary-doc", str(link_doc), "--json"])
            self.assertEqual(res_doc.returncode, 1, res_doc.stdout)
            self.assertEqual(json.loads(res_doc.stdout)["status"], "error")

            # 3. Escaping symlink inside repo must NOT read external secret content and must flag path_safety
            outside_secret = _write(
                base / "outside_secret.py",
                "SECRET_OUTSIDE_TOKEN = 'LocalDiarizer'\n",
            )
            _write(real_repo / "PRODUCT_BOUNDARY.md", "---\nforbidden_keywords: [LocalDiarizer]\n---\n")
            (real_repo / "src" / "escape.py").symlink_to(outside_secret)

            res_escape = _run_audit(["--root", str(real_repo), "--fail-on-violation", "--json"])
            self.assertEqual(res_escape.returncode, 2, res_escape.stdout)
            payload = json.loads(res_escape.stdout)
            self.assertEqual(payload["summary"]["by_check"]["path_safety"], 1)
            self.assertEqual(payload["summary"]["by_check"]["declared_non_goal_violation"], 0)
            self.assertNotIn("SECRET_OUTSIDE_TOKEN", res_escape.stdout)

    def test_zero_personal_path_leaks_in_skill_and_json_output(self) -> None:
        for fpath in (SKILL_MD, SCRIPT_PATH):
            text = fpath.read_text(encoding="utf-8")
            self.assertIsNone(
                _HOME_PATH_RE.search(text),
                f"Hardcoded personal home path found in {fpath.name}",
            )

        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp) / "leak-check"
            repo.mkdir()
            _create_compliant_repo(repo)
            proc = _run_audit(["--root", str(repo), "--json"])
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertIsNone(
                _HOME_PATH_RE.search(proc.stdout),
                f"JSON report leaked a personal home path: {proc.stdout}",
            )


if __name__ == "__main__":
    unittest.main()
